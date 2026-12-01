import asyncio
import logging
from collections.abc import Iterable

from pydantic import BaseModel
from redis.exceptions import RedisError

from src.modules.services.redis import RedisClient
from src.settings.db import RedisSettings, get_redis_settings

logger = logging.getLogger(__name__)


class ProgressStatusChanged(BaseModel):
    """IDs whose persisted processing status changed for an owner."""

    owner_id: int
    episode_ids: list[int]


def owner_progress_channel(settings: RedisSettings, owner_id: int) -> str:
    return f"{settings.progress_pubsub_ch}:owner:{owner_id}"


async def publish_progress_status(
    targets: Iterable[tuple[int, int]], settings: RedisSettings | None = None
) -> None:
    """Notify subscribers after the affected transaction has committed."""
    episodes_by_owner: dict[int, set[int]] = {}
    for owner_id, episode_id in targets:
        episodes_by_owner.setdefault(owner_id, set()).add(episode_id)

    if not episodes_by_owner:
        return

    settings = settings or get_redis_settings()
    redis = RedisClient()
    messages = [
        redis.async_publish(
            owner_progress_channel(settings, owner_id),
            ProgressStatusChanged(owner_id=owner_id, episode_ids=sorted(ids)).model_dump_json(),
        )
        for owner_id, ids in episodes_by_owner.items()
    ]
    messages.append(
        redis.async_publish(settings.progress_pubsub_ch, settings.progress_pubsub_signal)
    )
    try:
        await asyncio.wait_for(asyncio.gather(*messages), timeout=1.0)
    except RedisError, TimeoutError:
        logger.warning("Unable to publish committed episode statuses")
