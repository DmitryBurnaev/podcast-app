import asyncio
import logging
from collections.abc import Collection
from typing import Any

from redis.exceptions import RedisError

from src.modules.common.types import OwnerScope
from src.modules.db.repositories import EpisodeRepository, PodcastRepository
from src.modules.db.services import SASessionUOW
from src.modules.schemas.progress import (
    ProgressEpisodeResponse,
    ProgressItem,
    ProgressPodcastResponse,
    StreamEpisode,
    StreamProgress,
)
from src.modules.services.redis import RedisClient
from src.modules.utils.processing import check_state, progress_values

logger = logging.getLogger(__name__)


class ProgressOperations:

    @staticmethod
    async def stream_snapshot(
        user_scope: OwnerScope,
        episode_ids: Collection[int],
        *,
        include_active: bool,
    ) -> list[StreamEpisode]:
        async with SASessionUOW() as uow:
            return await EpisodeRepository(uow.session, scope=user_scope).stream_episodes(
                episode_ids, include_active=include_active
            )

    @staticmethod
    async def stream_progress(episodes: Collection[StreamEpisode]) -> dict[int, StreamProgress]:
        keys = {episode.download_key for episode in episodes if episode.download_key is not None}
        states: dict[str, Any] = {}
        if keys:
            try:
                states = await asyncio.wait_for(
                    RedisClient().async_get_many(keys, pkey="event_key"), timeout=1.0
                )
            except RedisError, TimeoutError, ValueError:
                logger.debug("Unable to read active progress from Redis")

        updates: dict[int, StreamProgress] = {}
        for episode in episodes:
            progress_result = progress_values(
                episode_status=episode.status,
                current_state=states.get(episode.download_key) if episode.download_key else None,
            )
            updates[episode.id] = StreamProgress(
                status=progress_result.status,
                completed=progress_result.completed,
                total_file_size=progress_result.total,
            )

        return updates

    @staticmethod
    async def get_progress(
        user_scope: OwnerScope, episode_id: int | None = None
    ) -> list[ProgressItem]:
        """Return active processing progress for the current user."""
        async with SASessionUOW() as uow:
            episode_repository = EpisodeRepository(uow.session, scope=user_scope)
            podcast_repository = PodcastRepository(uow.session, scope=user_scope)
            podcasts = {podcast.id: podcast for podcast in await podcast_repository.all()}
            if episode_id:
                episode = await episode_repository.first(id=episode_id)
                episodes = [episode] if episode else []
            else:
                episodes = await episode_repository.all_in_progress()

            states = await check_state(episodes)

        progress_items: list[ProgressItem] = []
        episodes_by_id = {episode.id: episode for episode in episodes}
        for state in states:
            episode = episodes_by_id[state["episode_id"]]
            podcast = podcasts.get(state["podcast_id"])
            progress_items.append(
                ProgressItem(
                    status=str(state["status"]),
                    completed=state["completed"],
                    current_file_size=state["current_file_size"],
                    total_file_size=state["total_file_size"],
                    episode=ProgressEpisodeResponse.model_validate(episode, from_attributes=True),
                    podcast=(
                        ProgressPodcastResponse.model_validate(podcast, from_attributes=True)
                        if podcast
                        else None
                    ),
                )
            )

        return progress_items
