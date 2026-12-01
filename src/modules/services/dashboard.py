import asyncio
import logging

from redis.exceptions import RedisError

from src.modules.common.types import OwnerScope
from src.modules.db import SASessionUOW
from src.modules.db.repositories import EpisodeRepository, PodcastRepository
from src.modules.schemas.statistics import DashboardSummary
from src.modules.services.redis import RedisClient

logger = logging.getLogger(__name__)
SUMMARY_TTL = 3600
REDIS_TIMEOUT = 0.15


def _dashboard_key(owner_id: int) -> str:
    return f"dashboard:summary:v2:{owner_id}"


async def invalidate_dashboard(*owner_ids: int) -> None:
    """Evict the owners' summaries after a committed content change."""
    keys = [_dashboard_key(owner_id) for owner_id in dict.fromkeys(owner_ids)]
    if not keys:
        return

    try:
        await asyncio.wait_for(RedisClient().async_delete(*keys), timeout=REDIS_TIMEOUT)
    except RedisError, TimeoutError:
        logger.warning("Unable to invalidate dashboard cache")


async def get_dashboard_summary(scope: OwnerScope) -> DashboardSummary:
    """Load the authenticated owner's dashboard summary."""
    cache = RedisClient()
    key = _dashboard_key(scope.user_id)
    try:
        cached = await asyncio.wait_for(cache.async_get(key), timeout=REDIS_TIMEOUT)
        if cached is not None:
            return DashboardSummary.model_validate(cached)

    except RedisError, TimeoutError:
        logger.debug("Dashboard cache unavailable")
        return await _read_summary(scope)

    except ValueError:
        logger.warning("Ignoring invalid dashboard cache entry")

    summary = await _read_summary(scope)
    try:
        await asyncio.wait_for(
            cache.async_set(key, summary.model_dump(mode="json"), ttl=SUMMARY_TTL),
            timeout=REDIS_TIMEOUT,
        )
    except RedisError, TimeoutError:
        logger.debug("Unable to cache dashboard summary")

    return summary


async def _read_summary(scope: OwnerScope) -> DashboardSummary:
    async with SASessionUOW() as uow:
        podcasts = await PodcastRepository(uow.session, scope=scope).dashboard_cards(limit=10)
        totals = await EpisodeRepository(uow.session, scope=scope).get_aggregated()

    return DashboardSummary(
        podcasts=podcasts,
        total_episodes=totals.total_count,
        total_size=totals.total_file_size,
    )
