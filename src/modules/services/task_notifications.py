"""Owner-scoped, short-lived state for background task notifications."""

import json
import logging
import asyncio
from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel
from rq.exceptions import NoSuchJobError
from rq.job import Job

from src.modules.services.progress_events import owner_progress_channel
from src.modules.services.redis import RedisClient
from src.settings.db import get_redis_settings

logger = logging.getLogger(__name__)
NOTIFICATION_TTL = 24 * 60 * 60


class TaskNotification(BaseModel):
    """Describe one owner's background task run and its latest state."""

    id: str
    owner_id: int
    kind: Literal["rss", "cover", "episode"]
    resource_id: int
    job_id: str
    status: Literal["queued", "running", "success", "error", "cancelled"]
    updated_at: float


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


async def store_notification(notification: TaskNotification) -> None:
    """Store each run independently and notify the owner's live connections."""
    redis = RedisClient().async_redis
    owner_key = f"task-notifications:owner:{notification.owner_id}"
    item_key = f"task-notifications:item:{notification.id}"
    notification.updated_at = datetime.now(UTC).timestamp()
    async with redis.pipeline(transaction=True) as pipe:
        pipe.set(item_key, notification.model_dump_json(), ex=NOTIFICATION_TTL)
        pipe.zadd(owner_key, {notification.id: notification.updated_at})
        pipe.zremrangebyscore(owner_key, "-inf", notification.updated_at - NOTIFICATION_TTL)
        pipe.expire(owner_key, NOTIFICATION_TTL)
        await pipe.execute()
    try:
        await redis.publish(
            owner_progress_channel(get_redis_settings(), notification.owner_id),
            json.dumps({"type": "task_notification", "notification": notification.model_dump()}),
        )
    except Exception:
        logger.exception("Unable to publish background task notification")


async def owner_notifications(owner_id: int) -> list[TaskNotification]:
    """Restore an owner's recent task states and reconcile terminal RQ results."""
    redis = RedisClient().async_redis
    owner_key = f"task-notifications:owner:{owner_id}"
    ids = await redis.zrangebyscore(
        owner_key, datetime.now(UTC).timestamp() - NOTIFICATION_TTL, "+inf"
    )
    if not ids:
        return []

    keys = [
        f"task-notifications:item:{item.decode() if isinstance(item, bytes) else item}"
        for item in ids
    ]
    values = await redis.mget(keys)
    notifications = [
        notification
        for value in values
        if value is not None
        for notification in [TaskNotification.model_validate_json(value)]
        if notification.owner_id == owner_id
    ]
    for notification in notifications:
        if notification.status not in {"queued", "running"}:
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
