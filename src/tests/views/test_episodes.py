from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, create_autospec
from urllib.parse import parse_qsl

import pytest
from jinja2 import Environment, FileSystemLoader
from litestar import Request
from litestar.exceptions import HTTPException, NotFoundException
from litestar.testing import RequestFactory
from sqlalchemy.ext.asyncio import AsyncSession

from src.modules.common.types import OwnerScope
from src.modules.db.repositories import EpisodeRepository, PodcastRepository
from src.modules.db.services import SASessionUOW
from src.modules.schemas.episodes import EpisodeResponse
from src.modules.views import episodes as episode_views
from src.modules.views.base import BaseViewController
from src.modules.services.episodes_operations import PodcastEpisodeOperations
from src.modules.views.episodes import (
    EpisodeCreateFragmentController,
    EpisodeDetailsController,
    EpisodesController,
    prepare_episode_filters,
)
from src.settings.app import AppSettings
from src.tests.factories import make_episode, make_file, make_podcast, make_user


def request_for(query: str = "") -> Request:
    parameters: dict[str, str | list[str]] = dict(parse_qsl(query))
    return RequestFactory().get("/episodes/", query_params=parameters, user=make_user())


class TestEpisodeFilters:
    def test_displayed_filters_are_preserved_and_mb_are_converted(self) -> None:
        displayed, prepared = prepare_episode_filters(
            {
                "status": "pending,error",
                "search": " text ",
                "podcast": "Podcast",
                "size_min": "0.5",
                "size_max": "2",
                "fragment": "1",
            }
        )
        assert displayed == {
            "status": "pending,error",
            "search": "text",
            "podcast": "Podcast",
            "size_min": "0.5",
            "size_max": "2",
        }
        assert prepared == {
            "statuses": "NEW,ERROR",
            "search": "text",
            "podcast__name": "Podcast",
            "audio__size__gte": 524288,
            "audio__size__lte": 2097152,
        }

    @pytest.mark.parametrize(
        "query",
        [
            {"status": "unknown"},
            {"size_min": "-1"},
            {"size_max": "NaN"},
            {"size_min": "Infinity"},
            {"size_max": "abc"},
            {"size_min": "2", "size_max": "1"},
        ],
    )
    def test_invalid_filters_return_bad_request(self, query: dict[str, str]) -> None:
        with pytest.raises(HTTPException) as error:
            prepare_episode_filters(query)
        assert error.value.status_code == 400


class TestEpisodesController:
    async def test_more_preserves_filters_and_returns_next_offset(
        self, app_settings: AppSettings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        uow = create_autospec(SASessionUOW, instance=True, spec_set=True)
        uow.session = create_autospec(AsyncSession, instance=True, spec_set=True)
        uow.__aenter__.return_value = uow
        repository = create_autospec(EpisodeRepository, instance=True, spec_set=True)
        episodes = [make_episode()]
        repository.all_paginated.return_value = (episodes, 30)
        monkeypatch.setattr(episode_views, "SASessionUOW", lambda: uow)
        monkeypatch.setattr(episode_views, "EpisodeRepository", lambda **_: repository)
        request = request_for("search=audio&offset=20")
        scope = OwnerScope(1)
        controller = EpisodesController.__new__(EpisodesController)

        result = await EpisodesController.get_more.fn(
            controller, request, app_settings, scope, 20, None
        )

        assert result.template_name == "snippets/episode_page.html"
        assert result.context == BaseViewController.get_base_context(request) | {
            "episodes": episodes,
            "filters": {"search": "audio"},
            "podcast_id": None,
            "next_offset": 21,
            "has_more": True,
        }
        repository.all_paginated.assert_awaited_once_with(offset=20, limit=20, search="audio")

    async def test_list_passes_display_filters_and_only_filters_episodes(
        self, app_settings: AppSettings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        uow = create_autospec(SASessionUOW, instance=True, spec_set=True)
        uow.session = create_autospec(AsyncSession, instance=True, spec_set=True)
        uow.__aenter__.return_value = uow
        uow.__aexit__.return_value = None
        episodes = [make_episode()]
        podcasts = [make_podcast()]
        episode_repository = create_autospec(EpisodeRepository, instance=True, spec_set=True)
        podcast_repository = create_autospec(PodcastRepository, instance=True, spec_set=True)
        episode_repository.all_paginated.return_value = (episodes, 1)
        podcast_repository.all_paginated.return_value = (podcasts, 1)
        monkeypatch.setattr(
            episode_views, "SASessionUOW", create_autospec(SASessionUOW, return_value=uow)
        )
        monkeypatch.setattr(
            episode_views,
            "EpisodeRepository",
            create_autospec(EpisodeRepository, return_value=episode_repository),
        )
        monkeypatch.setattr(
            episode_views,
            "PodcastRepository",
            create_autospec(PodcastRepository, return_value=podcast_repository),
        )
        request = request_for("status=pending&size_min=0.5&fragment=1")
        controller = EpisodesController.__new__(EpisodesController)
        result = await EpisodesController.get.fn(controller, request, app_settings, OwnerScope(1))
        assert result.template_name == "fragments/episodes.html"
        assert result.context == BaseViewController.get_base_context(request) | {
            "episodes": episodes,
            "has_more": False,
            "next_offset": 1,
            "podcasts": podcasts,
            "filters": {"status": "pending", "size_min": "0.5"},
            "current": "episodes",
            "title": "episodes",
            "page_shell": "fragments/base.html",
        }
        podcast_repository.all_paginated.assert_awaited_once_with(
            limit=app_settings.default_pagination_limit
        )
        episode_repository.all_paginated.assert_awaited_once_with(
            limit=app_settings.default_pagination_limit, statuses="NEW", audio__size__gte=524288
        )


class TestEpisodeCreateFragment:
    async def test_creation_renders_owned_episode(self, monkeypatch: pytest.MonkeyPatch) -> None:
        episode = make_episode(id=12, podcast_id=7)
        user = make_user()
        request = MagicMock(spec=Request)
        request.headers = {"HX-Request": "true"}
        request.form = AsyncMock(return_value={"sourceURL": "https://example.test/video"})
        request.user = user
        request.query_params = {}
        operations = create_autospec(PodcastEpisodeOperations, instance=True, spec_set=True)
        operations.create.return_value = EpisodeResponse.model_validate(episode).model_copy(
            update={"metadata_only": True}
        )
        uow = create_autospec(SASessionUOW, instance=True, spec_set=True)
        uow.session = create_autospec(AsyncSession, instance=True, spec_set=True)
        uow.__aenter__.return_value = uow
        repository = create_autospec(EpisodeRepository, instance=True, spec_set=True)
        repository.first.return_value = episode
        monkeypatch.setattr(episode_views, "PodcastEpisodeOperations", lambda: operations)
        monkeypatch.setattr(episode_views, "SASessionUOW", lambda: uow)
        monkeypatch.setattr(episode_views, "EpisodeRepository", lambda *args, **kwargs: repository)
        controller = EpisodeCreateFragmentController.__new__(EpisodeCreateFragmentController)
        scope = OwnerScope(user.id)

        response = await EpisodeCreateFragmentController.create_fragment.fn(
            controller, request, 7, scope
        )

        assert response.template_name == "snippets/episode_page.html"
        assert response.context["episodes"] == [episode]
        assert response.context["metadata_only"] is True
        assert operations.create.await_args.kwargs["podcast_id"] == 7
        assert operations.create.await_args.kwargs["user_scope"] == scope
        repository.first.assert_awaited_once_with(12)

    async def test_creation_rejects_non_htmx_requests(self) -> None:
        request = MagicMock(spec=Request)
        request.headers = {}
        controller = EpisodeCreateFragmentController.__new__(EpisodeCreateFragmentController)
        with pytest.raises(HTTPException) as error:
            await EpisodeCreateFragmentController.create_fragment.fn(
                controller, request, 7, OwnerScope(1)
            )
        assert error.value.status_code == 403


class TestEpisodeDetailsController:
    @pytest.mark.parametrize("outcome", ["accepted", "not_found", "no_source", "queue_error"])
    async def test_refresh_cover_checks_ownership_and_reports_queue_errors(
        self, monkeypatch: pytest.MonkeyPatch, outcome: str
    ) -> None:
        episode = make_episode(id=42)
        episode.image = make_file()
        episode.image.source_url = (
            "https://example.test/cover.jpg" if outcome != "no_source" else ""
        )
        uow = create_autospec(SASessionUOW, instance=True, spec_set=True)
        uow.session = create_autospec(AsyncSession, instance=True, spec_set=True)
        uow.__aenter__.return_value = uow
        repository = create_autospec(EpisodeRepository, instance=True, spec_set=True)
        repository.first.return_value = None if outcome == "not_found" else episode
        repository_factory = create_autospec(EpisodeRepository, return_value=repository)
        monkeypatch.setattr(episode_views, "SASessionUOW", lambda: uow)
        monkeypatch.setattr(episode_views, "EpisodeRepository", repository_factory)
        enqueue = AsyncMock(
            side_effect=RuntimeError("queue unavailable") if outcome == "queue_error" else None
        )
        monkeypatch.setattr(EpisodeDetailsController, "_run_task", enqueue)
        request = MagicMock(spec=Request)
        scope = OwnerScope(7)
        controller = EpisodeDetailsController.__new__(EpisodeDetailsController)

        if outcome == "accepted":
            result = await EpisodeDetailsController.refresh_cover.fn(controller, 42, request, scope)
            assert result == {"status": "accepted"}
            enqueue.assert_awaited_once()
            assert enqueue.await_args.args == (request.app, episode_views.DownloadEpisodeImageTask)
            assert enqueue.await_args.kwargs["episode_id"] == 42
            assert enqueue.await_args.kwargs["force"] is True
            assert enqueue.await_args.kwargs["notification"].owner_id == 7
        else:
            with pytest.raises(HTTPException) as error:
                await EpisodeDetailsController.refresh_cover.fn(controller, 42, request, scope)
            assert (
                error.value.status_code
                == {"not_found": 404, "no_source": 409, "queue_error": 503}[outcome]
            )
            if outcome != "queue_error":
                enqueue.assert_not_awaited()

        repository_factory.assert_called_once_with(uow.session, scope=scope)
        repository.first.assert_awaited_once_with(42)

    @pytest.mark.parametrize("missing", [False, True])
    async def test_details_pass_owned_episode_context_or_not_found(
        self, monkeypatch: pytest.MonkeyPatch, missing: bool
    ) -> None:
        episode = make_episode()
        episode.podcast = make_podcast()
        uow = create_autospec(SASessionUOW, instance=True, spec_set=True)
        uow.session = create_autospec(AsyncSession, instance=True, spec_set=True)
        uow.__aenter__.return_value = uow
        uow.__aexit__.return_value = None
        repository = create_autospec(EpisodeRepository, instance=True, spec_set=True)
        repository.first.return_value = None if missing else episode
        monkeypatch.setattr(
            episode_views, "SASessionUOW", create_autospec(SASessionUOW, return_value=uow)
        )
        monkeypatch.setattr(
            episode_views,
            "EpisodeRepository",
            create_autospec(EpisodeRepository, return_value=repository),
        )
        request = request_for("fragment=1")
        controller = EpisodeDetailsController.__new__(EpisodeDetailsController)
        if missing:
            with pytest.raises(NotFoundException):
                await EpisodeDetailsController.get_detail.fn(
                    controller, episode.id, request, OwnerScope(1)
                )
            return
        result = await EpisodeDetailsController.get_detail.fn(
            controller, episode.id, request, OwnerScope(1)
        )
        assert result.template_name == "fragments/episodes_detail.html"
        assert result.context == BaseViewController.get_base_context(request) | {
            "episode": episode,
            "podcast": episode.podcast,
            "audio_url": None,
            "source_url": episode.watch_url,
            "episode_size": 0,
            "current": "episodes",
            "title": episode.title,
            "page_shell": "fragments/base.html",
        }


class TestFragmentContext:
    @pytest.mark.parametrize(
        "template",
        [
            "index.html",
            "podcasts.html",
            "podcasts_detail.html",
            "episodes.html",
            "episodes_detail.html",
        ],
    )
    def test_fragment_selects_template_and_preserves_context(self, template: str) -> None:
        request = request_for("fragment=1")
        controller = BaseViewController.__new__(BaseViewController)
        response = controller.get_response_template(template, {"title": "Original"}, request)
        assert response.template_name == f"fragments/{template}"
        assert response.context == BaseViewController.get_base_context(request) | {
            "title": "Original",
            "page_shell": "fragments/base.html",
        }


class TestFragmentTemplateCompilation:
    def test_fragment_inheritance_and_region_blocks_compile(self) -> None:
        """Compile only; view assertions do not render or snapshot HTML."""
        directory = Path(__file__).resolve().parents[2] / "templates"
        engine = Environment(loader=FileSystemLoader(directory))
        regions = {
            "index.html": {"refresh_overview"},
            "podcasts.html": {"refresh_podcasts"},
            "podcasts_detail.html": {"refresh_podcast_summary", "refresh_episodes"},
            "episodes.html": {"refresh_episodes"},
            "episodes_detail.html": {
                "refresh_episode_title",
                "refresh_episode_state",
                "refresh_episode_metadata",
            },
        }
        for name, required_blocks in regions.items():
            assert required_blocks <= engine.get_template(name).blocks.keys()
            assert "fragment_content" in engine.get_template(f"fragments/{name}").blocks
        engine.get_template("fragments/base.html")
