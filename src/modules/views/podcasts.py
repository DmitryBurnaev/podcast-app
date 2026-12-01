from typing import ClassVar

from litestar import Request, get
from litestar.di import NamedDependency
from litestar.params import FromPath
from litestar.response import Response, Template

from src.modules.db import SASessionUOW
from src.modules.db.models import Podcast
from src.modules.db.repositories import EpisodeRepository, PodcastRepository
from src.modules.common.types import OwnerScope
from src.modules.services.statistic import StatisticService
from src.modules.views.base import BaseViewController
from src.modules.views.covers import CoverController
from src.modules.common.types import AppRequest
from src.settings.app import AppSettings
from src.modules.utils.common import cut_string


class PodcastsController(BaseViewController):
    @get("/podcasts/")
    async def get(
        self,
        request: AppRequest,
        user_scope: NamedDependency[OwnerScope],
    ) -> Template:
        """Render the podcast list page."""

        async with SASessionUOW() as uow:
            podcast_repository = PodcastRepository(session=uow.session, scope=user_scope)
            podcasts, _ = await podcast_repository.all_with_aggregations()

        return self.get_response_template(
            template_name="podcasts.html",
            context={
                "podcasts": podcasts,
                "current": "podcasts",
                "title": "Podcasts",
            },
            request=request,
        )


class PodcastsDetailsController(BaseViewController):
    @get("/podcasts/{podcast_id:int}/")
    async def get_detail(
        self,
        podcast_id: FromPath[int],
        request: AppRequest,
        user_scope: NamedDependency[OwnerScope],
        settings: NamedDependency[AppSettings],
    ) -> Template:
        """Get podcast detail page with episodes list"""

        async with SASessionUOW() as uow:
            podcast_repository = PodcastRepository(session=uow.session, scope=user_scope)
            episode_repository = EpisodeRepository(session=uow.session, scope=user_scope)
            podcast = await podcast_repository.get(podcast_id)
            episodes, total = await episode_repository.all_paginated(
                podcast_id=podcast_id,
                limit=settings.default_pagination_limit,
            )
            service = StatisticService(uow, scope=user_scope)
            podcast_stats = await service.get_podcast_statistics(podcast_id)

        return self.get_response_template(
            template_name="podcasts_detail.html",
            context={
                "podcast": podcast,
                "episodes": episodes,
                "has_more": len(episodes) < total,
                "next_offset": len(episodes),
                "podcast_id": podcast_id,
                "podcast_stats": podcast_stats,
                "current": "podcasts",
                "title": cut_string(podcast.name, max_length=32),
            },
            request=request,
        )


class PodcastCoverController(CoverController):
    """Serves podcast cover image from local cache or S3, caching on first request."""

    cache_dir_prefix: ClassVar[str] = "podcasts"
    cache_file_prefix: ClassVar[str] = "podcast_cover"

    @get("/podcasts/{podcast_id:int}/cover/")
    async def get_cover(
        self,
        podcast_id: FromPath[int],
        request: Request,
    ) -> Response:
        return await self.cover_response(request, Podcast, podcast_id)
