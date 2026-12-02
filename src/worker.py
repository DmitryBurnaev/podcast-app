import asyncio
import logging
import logging.config
import os
import sys
from typing import TYPE_CHECKING

from redis import Redis
from rq import Worker
import sentry_sdk
from sentry_sdk.integrations.rq import RqIntegration
from sentry_sdk.integrations.logging import LoggingIntegration

from src.main import DbStartMode, lifespan
from src.settings.app import AppSettings, get_app_settings

if TYPE_CHECKING:
    from pathlib import Path

    from redis.client import Pipeline


class ContainerWorker(Worker):
    heartbeat_file: Path | None = None

    def heartbeat(self, timeout: int | None = None, pipeline: Pipeline | None = None) -> None:
        super().heartbeat(timeout=timeout, pipeline=pipeline)
        if self.heartbeat_file is not None and self.pid == os.getpid():
            self.heartbeat_file.touch()


async def run_worker() -> None:
    """Runs RQ worker for consuming background tasks (like downloading providers tracks)"""
    settings: AppSettings = get_app_settings()
    logging.config.dictConfig(dict(settings.log.dict_config))

    if settings.sentry_dsn:
        sentry_logging = LoggingIntegration(level=logging.INFO, event_level=logging.ERROR)
        sentry_sdk.init(settings.sentry_dsn, integrations=[RqIntegration(), sentry_logging])

    # Must match `PodcastApp.rq_queue_name` (settings.rq_queue_name); can be overridden by args
    queue_names = sys.argv[1:] or [settings.rq_queue_name]

    async with lifespan(settings, start_msg_suffix="RQ", db_start_mode=DbStartMode.VERIFY):
        worker = ContainerWorker(queue_names, connection=Redis(*settings.redis.connection_tuple))
        worker.heartbeat_file = settings.rq_heartbeat_file
        worker.work()


if __name__ == "__main__":
    asyncio.run(run_worker())
