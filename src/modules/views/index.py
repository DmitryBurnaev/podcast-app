from litestar import get
from litestar.di import NamedDependency
from litestar.response import Template

from src.modules.common.types import AppRequest
from src.modules.db import SASessionUOW
from src.modules.db.repositories import EpisodeRepository, PodcastRepository
from src.modules.common.types import OwnerScope
from src.modules.services.statistic import StatisticService
from src.modules.views.base import BaseViewController


class IndexController(BaseViewController):
    @get("/")
    async def get(
        self,
        request: AppRequest,
        user_scope: NamedDependency[OwnerScope],
    ) -> Template:
        """Render the application dashboard."""
        async with SASessionUOW() as uow:
            podcast_repository = PodcastRepository(session=uow.session, scope=user_scope)
            podcasts, _ = await podcast_repository.all_with_aggregations()
            episodes_repository = EpisodeRepository(session=uow.session, scope=user_scope)
            recent_episodes = await episodes_repository.recent_for_dashboard(limit=7)
            stats = await StatisticService(uow, scope=user_scope).get_app_statistics()

        return self.get_response_template(
            template_name="index.html",
            context={
                "podcasts": podcasts,
                "recent_episodes": recent_episodes,
                "current": "home",
                "stats": stats,
            },
            request=request,
        )
