from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.modules.views.index import IndexController
from src.modules.common.types import OwnerScope
from src.modules.schemas.statistics import DashboardPodcast, DashboardSummary
from src.tests.mocks import MockUOW


def _controller() -> IndexController:
    return IndexController.__new__(IndexController)


async def _get(
    controller: IndexController, request: SimpleNamespace, user_scope: OwnerScope
) -> object:
    return await IndexController.get.fn(controller, request, user_scope)


class TestIndexController:
    async def test_get__passes_dashboard_context_to_template(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        request = SimpleNamespace(user=SimpleNamespace(id=1, dashboard_revision=9))
        template = object()
        podcasts = [
            DashboardPodcast(id=1, name="Podcast", description="Description", image_id=None)
        ]
        recent_episodes = [object()]
        summary = DashboardSummary(podcasts=podcasts, total_episodes=1, total_size=0)
        episode_repository = SimpleNamespace(
            recent_for_dashboard=AsyncMock(return_value=recent_episodes)
        )
        get_summary = AsyncMock(return_value=summary)
        controller = _controller()
        controller.get_response_template = Mock(return_value=template)
        monkeypatch.setattr("src.modules.views.index.SASessionUOW", lambda: MockUOW())
        monkeypatch.setattr(
            "src.modules.views.index.EpisodeRepository",
            Mock(return_value=episode_repository),
        )
        monkeypatch.setattr("src.modules.views.index.get_dashboard_summary", get_summary)

        result = await _get(controller, request, OwnerScope(user_id=1))

        assert result is template
        get_summary.assert_awaited_once_with(OwnerScope(user_id=1), 9)
        episode_repository.recent_for_dashboard.assert_awaited_once_with(limit=7)
        controller.get_response_template.assert_called_once_with(
            template_name="index.html",
            context={
                "podcasts": podcasts,
                "recent_episodes": recent_episodes,
                "current": "home",
                "stats": summary,
            },
            request=request,
        )
