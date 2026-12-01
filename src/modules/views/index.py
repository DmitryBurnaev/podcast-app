from litestar import get
from litestar.di import NamedDependency
from litestar.response import Template

from src.modules.common.types import AppRequest
from src.modules.db import SASessionUOW
from src.modules.db.repositories import EpisodeRepository
from src.modules.common.types import OwnerScope
from src.modules.services.dashboard import get_dashboard_summary
from src.modules.views.base import BaseViewController


class IndexController(BaseViewController):
    @get("/")
    async def get(
        self,
        request: AppRequest,
        user_scope: NamedDependency[OwnerScope],
    ) -> Template:
        """Render the application dashboard."""
        summary = await get_dashboard_summary(user_scope, request.user.dashboard_revision)
        async with SASessionUOW() as uow:
            episodes_repository = EpisodeRepository(session=uow.session, scope=user_scope)
            recent_episodes = await episodes_repository.recent_for_dashboard(limit=7)

        return self.get_response_template(
            template_name="index.html",
            context={
                "podcasts": summary.podcasts,
                "recent_episodes": recent_episodes,
                "current": "home",
                "stats": summary,
            },
            request=request,
        )
