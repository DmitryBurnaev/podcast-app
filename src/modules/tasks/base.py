import enum
import asyncio
import logging
from collections.abc import Iterator
from typing import Any

from rq.job import Job
from sqlalchemy.ext.asyncio import AsyncSession

from src.modules.db import SASessionUOW, close_database, initialize_database
from src.modules.services.redis import RedisClient, close_async_redis_connection
from src.modules.services.task_notifications import TaskNotification, store_notification
from src.modules.utils.processing import TaskContext
from src.settings.app import AppSettings, get_app_settings

logger = logging.getLogger(__name__)


class TaskResultCode(enum.StrEnum):
    """Outcome codes returned by background tasks."""

    SUCCESS = "SUCCESS"
    SKIP = "SKIP"
    ERROR = "ERROR"
    CANCEL = "CANCEL"
    PENDING = "PENDING"


class RQTask:
    """Base class for RQ tasks implementation."""

    def __init__(self, db_session: AsyncSession | None = None) -> None:
        self._db_session: AsyncSession | None = db_session
        self._uow: SASessionUOW | None = None
        self._task_context: TaskContext | None = None
        self.settings: AppSettings = get_app_settings()
        self.notification: TaskNotification | None = None

    async def run(self, *args: Any, **kwargs: Any) -> TaskResultCode:
        """Execute task-specific work inside the active transaction."""
        raise NotImplementedError

    async def after_commit(self) -> None:
        """Publish effects that depend on the task transaction being visible."""

    def __call__(self, *args: Any, **kwargs: Any) -> TaskResultCode:
        """Run the task with its database lifecycle and publish its result."""
        logger.info("==== STARTED task %s ====", self.name)

        # RQ runs each job in asyncio.run(); async engine must bind to that loop, not the
        # worker's outer lifespan loop (see worker.py DbStartMode.VERIFY).
        async def _run_with_db() -> TaskResultCode:
            await self._notify("running")
            try:
                await initialize_database()
                result = await self._perform_and_run(*args, **kwargs)
            except Exception:
                logger.exception("Unable to execute task %s", self.name)
                await self._notify("error")
                raise
            else:
                status = {
                    TaskResultCode.SUCCESS: "success",
                    TaskResultCode.CANCEL: "cancelled",
                }.get(result, "error")
                await self._notify(status)
                return result
            finally:
                await close_database()
                await close_async_redis_connection()

        finish_code = asyncio.run(_run_with_db())
        logger.info("==== SUCCESS task %s | code %s ====", self.name, finish_code)
        return finish_code

    async def _notify(self, status: str) -> None:
        if self.notification is None:
            return
        try:
            updated = self.notification.model_copy(update={"status": status})
            await store_notification(updated)
        except Exception:
            logger.exception("Unable to persist background task notification")

    def __eq__(self, other: object) -> bool:
        """Can be used for test's simplify"""
        return isinstance(other, self.__class__) and self.__class__ == other.__class__

    async def _perform_and_run(self, *args, **kwargs) -> TaskResultCode:
        """Allows calling `self.run` in transaction block with catching any exceptions"""

        self.task_context = self._prepare_task_context(*args, **kwargs)

        try:
            async with SASessionUOW() as uow:
                self._uow = uow
                self.db_session = uow.session
                result = await self.run(*args, **kwargs)
                await uow.commit()

        except Exception as exc:
            if self._db_session is not None:
                await self._db_session.rollback()

            result = TaskResultCode.ERROR
            logger.exception("Couldn't perform task %s | error %r", self.name, exc)

        else:
            try:
                await self.after_commit()
            except Exception:
                logger.exception("Post-commit hook failed for task %s", self.name)

        finally:
            self._uow = None

        return result

    @property
    def uow(self) -> SASessionUOW:
        """Return the transaction boundary active for the current task run."""
        if self._uow is None:
            raise RuntimeError("No unit of work available")
        return self._uow

    @property
    def db_session(self) -> AsyncSession:
        """Return the active database session for the task."""
        if self._db_session is None:
            raise RuntimeError("No database session available")
        return self._db_session

    @db_session.setter
    def db_session(self, value: AsyncSession | None) -> None:
        """Set the active database session for the task."""
        self._db_session = value

    @property
    def task_context(self) -> TaskContext:
        """Return the task context with job metadata."""
        if self._task_context is None:
            raise RuntimeError("No task context available")
        return self._task_context

    @task_context.setter
    def task_context(self, value: TaskContext | None) -> None:
        """Set the task context with job metadata."""
        self._task_context = value

    @property
    def name(self) -> str:
        """Return the task class name used in logs and job ids."""
        return self.__class__.__name__

    @classmethod
    def get_subclasses(cls) -> Iterator[type["RQTask"]]:
        """Yield all recursive task subclasses."""
        for subclass in cls.__subclasses__():
            yield from subclass.get_subclasses()
            yield subclass

    @classmethod
    def get_job_id(cls, *task_args: Any, **task_kwargs: Any) -> str:
        """Build a deterministic RQ job id for task arguments."""
        kw_pairs = [f"{key}_{value}" for key, value in task_kwargs.items()]
        return f"{cls.__name__.lower()}_{'_'.join(map(str, task_args))}_{'_'.join(kw_pairs)}_"

    @classmethod
    def cancel_task(cls, *task_args: Any, **task_kwargs: Any) -> None:
        """Cancel a queued or running RQ job for task arguments."""
        job_id = cls.get_job_id(*task_args, **task_kwargs)
        logger.warning("Trying to cancel task %s", job_id)
        try:
            job = Job.fetch(job_id, connection=RedisClient().sync_redis)
            job.cancel()
        except Exception as exc:
            logger.exception("Couldn't cancel task %s: %r", job_id, exc)
        else:
            logger.info("Canceled task %s", job_id)

    def _prepare_task_context(self, *args, **kwargs) -> TaskContext:
        return TaskContext(job_id=self.get_job_id(*args, **kwargs))
