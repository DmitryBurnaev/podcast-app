import asyncio
import logging

from redis.exceptions import RedisError

from src.modules.common.types import OwnerScope
from src.modules.db import SASessionUOW
from src.modules.db.repositories import EpisodeRepository, PodcastRepository
from src.modules.schemas.statistics import DashboardSummary
from src.modules.services.redis import RedisClient

logger = logging.getLogger(__name__)
SUMMARY_TTL = 120
REDIS_TIMEOUT = 0.15


async def get_dashboard_summary(scope: OwnerScope, revision: int) -> DashboardSummary:
    """Load the authenticated owner's summary for the database revision seen by auth."""
    cache = RedisClient()
    key = f"dashboard:summary:v2:{scope.user_id}:{revision}"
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
