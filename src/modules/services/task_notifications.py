"""Owner-scoped Redis history for task runs and browser feedback."""

import asyncio
import json
import logging
from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel
from rq.exceptions import NoSuchJobError
from rq.job import Job

from src.modules.schemas.notifications import OperationFeedback
from src.modules.services.progress_events import owner_progress_channel
from src.modules.services.redis import RedisClient
from src.settings.db import get_redis_settings

logger = logging.getLogger(__name__)
RQ_RESULT_TTL = 24 * 60 * 60
NOTIFICATION_TTL = 7 * 24 * 60 * 60


class FeedbackNotification(BaseModel):
    """Persist an individual browser operation independently of RQ."""

    id: str
    owner_id: int
    updated_at: float
    feedback: OperationFeedback

    @property
    def finished(self) -> bool:
        """Exclude pending browser feedback, including previously stored records."""
        return self.feedback.level != "pending"


class TaskNotification(BaseModel):
    """Describe one owner's background task run and its latest state."""

    id: str
    owner_id: int
    kind: Literal["rss", "cover", "episode"]
    resource_id: int
    job_id: str
    status: Literal["queued", "running", "success", "error", "cancelled"]
    updated_at: float

    @property
    def finished(self) -> bool:
        """Only completed operations belong in the drawer and its unread count."""
        return self.status in {"success", "error", "cancelled"}


def new_notification(
    owner_id: int, kind: Literal["rss", "cover", "episode"], resource_id: int, job_id: str
) -> TaskNotification:
    """Create a distinct queued notification for a background task run."""
    return TaskNotification(
        id=uuid4().hex,
        owner_id=owner_id,
        kind=kind,
        resource_id=resource_id,
        job_id=job_id,
        status="queued",
        updated_at=datetime.now(UTC).timestamp(),
    )


def _owner_key(owner_id: int) -> str:
    return f"task-notifications:owner:{owner_id}"


def _unread_key(owner_id: int) -> str:
    return f"task-notifications:unread:{owner_id}"


def _item_key(item_id: str) -> str:
    return f"task-notifications:item:{item_id}"


async def _publish(owner_id: int, task: TaskNotification | None = None) -> None:
    payload = (
        {"type": "task_notification", "notification": task.model_dump()}
        if task
        else {"type": "history_changed", "owner_id": owner_id}
    )
    try:
        await RedisClient().async_redis.publish(
            owner_progress_channel(get_redis_settings(), owner_id), json.dumps(payload)
        )
    except Exception:
        logger.exception("Unable to publish notification update for owner %s", owner_id)


async def store_feedback(owner_id: int, feedback: OperationFeedback) -> None:
    """Assign the owner, identifier and timestamp on the server."""
    await store_notification(
        FeedbackNotification(
            id=f"feedback-{uuid4().hex}", owner_id=owner_id, updated_at=0, feedback=feedback
        )
    )


async def store_notification(notification: TaskNotification | FeedbackNotification) -> None:
    """Update history and unread membership together, then notify live sessions."""
    if isinstance(notification, FeedbackNotification) and not notification.finished:
        return

    redis = RedisClient().async_redis
    owner_id = notification.owner_id
    task = notification if isinstance(notification, TaskNotification) else None
    notification.updated_at = datetime.now(UTC).timestamp()
    scores = {notification.id: notification.updated_at}
    history = _owner_key(owner_id)
    unread = _unread_key(owner_id)
    async with redis.pipeline(transaction=True) as pipe:
        pipe.set(_item_key(notification.id), notification.model_dump_json(), ex=NOTIFICATION_TTL)
        pipe.zadd(history, scores)
        if notification.finished:
            pipe.zadd(unread, scores)
        else:
            pipe.zrem(unread, notification.id)
        for key in (history, unread):
            pipe.zremrangebyscore(key, "-inf", notification.updated_at - NOTIFICATION_TTL)
            pipe.expire(key, NOTIFICATION_TTL)
        await pipe.execute()
    await _publish(owner_id, task)


async def _ids(key: str, since: float) -> list[str]:
    ids = await RedisClient().async_redis.zrangebyscore(key, since, "+inf")
    return [item.decode() if isinstance(item, bytes) else str(item) for item in ids]


async def unread_count(owner_id: int) -> int:
    """Count retained unread items in Redis without loading the history."""
    cutoff = datetime.now(UTC).timestamp() - NOTIFICATION_TTL
    return await RedisClient().async_redis.zcount(_unread_key(owner_id), cutoff, "+inf")


async def unread_ids(owner_id: int) -> set[str]:
    """Return only unread IDs still inside the retention window."""
    cutoff = datetime.now(UTC).timestamp() - NOTIFICATION_TTL
    return set(await _ids(_unread_key(owner_id), cutoff))


async def mark_read(owner_id: int, through: float) -> None:
    """Acknowledge the displayed snapshot without consuming later task results."""
    redis = RedisClient().async_redis
    async with redis.pipeline(transaction=True) as pipe:
        pipe.zremrangebyscore(_unread_key(owner_id), "-inf", through)
        await pipe.execute()
    await _publish(owner_id)


async def clear_notifications(owner_id: int) -> None:
    """Remove only this user's history. Leave queue and RSS tracking keys intact."""
    ids = await _ids(_owner_key(owner_id), float("-inf"))
    if ids:
        async with RedisClient().async_redis.pipeline(transaction=True) as pipe:
            pipe.delete(*(_item_key(item) for item in ids))
            pipe.zrem(_owner_key(owner_id), *ids)
            pipe.zrem(_unread_key(owner_id), *ids)
            await pipe.execute()
    await _publish(owner_id)


async def stored_notifications(
    owner_id: int, *, tasks_only: bool = False
) -> list[TaskNotification | FeedbackNotification]:
    """Load retained items, limiting pop-up replay to the original 24-hour window."""
    window = RQ_RESULT_TTL if tasks_only else NOTIFICATION_TTL
    ids = await _ids(_owner_key(owner_id), datetime.now(UTC).timestamp() - window)
    if tasks_only:
        ids = [item for item in ids if not item.startswith("feedback-")]
    if not ids:
        return []

    values = await RedisClient().async_redis.mget([_item_key(item) for item in ids])
    result: list[TaskNotification | FeedbackNotification] = []
    for item, value in zip(ids, values, strict=True):
        if not value:
            continue
        model = FeedbackNotification if item.startswith("feedback-") else TaskNotification
        notification = model.model_validate_json(value)
        if notification.owner_id == owner_id and (tasks_only or notification.finished):
            result.append(notification)
    return result


async def owner_notifications(owner_id: int) -> list[TaskNotification]:
    """Restore recent task states and reconcile terminal RQ results."""
    notifications = [
        item
        for item in await stored_notifications(owner_id, tasks_only=True)
        if isinstance(item, TaskNotification)
    ]
    for notification in notifications:
        if notification.finished:
            continue
        try:
            status = await asyncio.to_thread(_rq_status, notification)
        except Exception:
            logger.exception("Unable to reconcile background task status")
            continue
        if status and status != notification.status:
            notification.status = status
            await store_notification(notification)
    return notifications


def _rq_status(notification: TaskNotification) -> Literal["success", "error", "cancelled"] | None:
    try:
        job = Job.fetch(notification.job_id, connection=RedisClient().sync_redis)
    except NoSuchJobError:
        return None
    task = job.instance
    attached = getattr(task, "notification", None)
    if attached is None or attached.id != notification.id:
        return None
    state = job.get_status(refresh=True)
    if state in {"failed", "stopped"}:
        return "error"
    if state == "canceled":
        return "cancelled"
    if state == "finished":
        result = job.return_value(refresh=True)
        if result == "SUCCESS":
            return "success"
        if result == "CANCEL":
            return "cancelled"
        return "error"
    return None
