"""Browser JSON contracts through real auth, UoWs and isolated PostgreSQL."""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, create_autospec
from uuid import uuid4
from xml.etree import ElementTree

import pytest
from litestar.testing import TestClient
from redis.exceptions import ConnectionError as RedisConnectionError
from rq.exceptions import NoSuchJobError
from rq.job import Job
from sqlalchemy import event, func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from starlette.requests import Request

from src.main import PodcastApp, make_app
from src.modules.admin.app import make_admin
from src.modules.admin.views.podcasts import PodcastAdminView
from src.modules.auth.tokens import AuthTokenType, TokenPayload, encode_jwt
from src.modules.common.constants import SourceType, format_file_size
from src.modules.common.types import OwnerScope, SystemScope
from src.modules.db.models import Episode, File, Podcast, User, UserSession
from src.modules.db.models.media import MediaType
from src.modules.db.models.podcasts import EpisodeStatus
from src.modules.db.repositories import EpisodeRepository, FileRepository
from src.modules.schemas.notifications import OperationFeedback
from src.modules.services.task_notifications import (
    new_notification,
    store_feedback,
    store_notification,
    stored_notifications,
    unread_ids,
)
from src.modules.services import podcasts_operations
from src.modules.tasks import DownloadEpisodeImageTask, DownloadEpisodeTask, GenerateRSSTask
from src.modules.tasks.base import TaskResultCode
from src.modules.utils.common import SourceMediaInfo, utcnow
from src.settings.app import AppSettings
from src.tests.conftest import _make_settings
from src.tests.fakes import (
    FakeLifecycle,
    FakeMediaSource,
    FakeRedis,
    FakeStorage,
    FakeTaskQueue,
)

pytestmark = pytest.mark.usefixtures("use_functional_session_factory")
SOURCE_URL = "https://www.youtube.com/watch?v=abcdefghijk"


@dataclass
class BrowserSession:
    client: TestClient[PodcastApp]
    settings: AppSettings
    bearer: str
    session_id: str


@pytest.fixture
async def browser_session(
    db_user: User,
    functional_session: AsyncSession,
    mocked_app_lifecycle: FakeLifecycle,
    mocked_rq_queue: FakeTaskQueue,
    mocked_redis: FakeRedis,
    mocked_storage: FakeStorage,
    mocked_media_source: FakeMediaSource,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[BrowserSession]:
    settings = _make_settings(api_debug_mode=False)
    monkeypatch.setattr("src.modules.auth.backends.get_app_settings", lambda: settings)
    monkeypatch.setattr("src.modules.services.episodes.get_app_settings", lambda: settings)
    monkeypatch.setattr("src.modules.tasks.base.get_app_settings", lambda: settings)
    session_id = str(uuid4())
    cookie, expires_at = encode_jwt(
        TokenPayload(db_user.id, session_id, AuthTokenType.COOKIE), settings, expires_in=3600
    )
    bearer, _ = encode_jwt(TokenPayload(db_user.id, session_id), settings, expires_in=3600)
    functional_session.add(
        UserSession(
            public_id=session_id, user_id=db_user.id, expired_at=expires_at.replace(tzinfo=UTC)
        )
    )
    await functional_session.commit()
    mocked_media_source.media_info[SOURCE_URL] = (
        "",
        SourceMediaInfo(
            SOURCE_URL, "abcdefghijk", "Description", "", "New episode", "Author", 60, []
        ),
    )
    with TestClient(make_app(settings=settings), raise_server_exceptions=False) as client:
        settings.site_url = str(client.base_url).rstrip("/")
        client.cookies.set(settings.auth.session_cookie_name, cookie)
        client.headers.update(
            {"Origin": str(client.base_url).rstrip("/"), "X-Requested-With": "XMLHttpRequest"}
        )
        yield BrowserSession(client, settings, bearer, session_id)


async def add_episode(
    session: AsyncSession, user: User, podcast: Podcast, status: EpisodeStatus = EpisodeStatus.NEW
) -> Episode:
    episode = Episode(
        title="Original",
        source_id=uuid4().hex[:11],
        source_type=SourceType.YOUTUBE,
        podcast_id=podcast.id,
        owner_id=user.id,
        status=status,
        length=60,
    )
    session.add(episode)
    await session.commit()
    await session.refresh(episode)
    return episode


class TestNotificationHistory:
    async def test_drawer_fragments_acknowledge_only_on_open(
        self, browser_session: BrowserSession, db_podcast: Podcast, db_user: User
    ) -> None:
        client = browser_session.client
        client.headers["HX-Request"] = "true"
        url = "/notifications/"
        assert "No notifications" in client.get(url).text
        task = new_notification(db_user.id, "rss", db_podcast.id, "job")
        await store_notification(task.model_copy(update={"status": "success"}))
        await store_feedback(db_user.id, OperationFeedback(message="<b>Oops</b>", level="error"))
        assert 'class="notification-count">2</span>' in client.get(url + "count/").text
        snapshot = client.get(url)
        assert snapshot.status_code == 200
        assert snapshot.headers["content-type"].startswith("text/html")
        assert f'href="/podcasts/{db_podcast.id}/"' in snapshot.text
        assert db_podcast.name in snapshot.text
        assert "&lt;b&gt;Oops&lt;/b&gt;" in snapshot.text
        assert snapshot.text.count("<article") == 1
        assert 'data-level="success"' in snapshot.text
        assert 'data-level="error"' in snapshot.text
        assert 'hx-swap-oob="innerHTML"' in snapshot.text
        assert await unread_ids(db_user.id)
        denied = client.post(url + "open/", headers={"Origin": "https://other.example"})
        assert denied.status_code == 403
        opened = client.post(url + "open/")
        assert opened.status_code == 200
        assert "data-opening" in opened.text
        assert opened.text.count('class="history-marker">New') == 2
        assert not await unread_ids(db_user.id)
        assert not client.get(url + "count/").text.strip()
        assert client.get(url).text.count('class="history-marker" hidden') == 2

    async def test_admin_can_clear_one_users_history(
        self,
        monkeypatch: pytest.MonkeyPatch,
        mocked_app_lifecycle: FakeLifecycle,
        mocked_rq_queue: FakeTaskQueue,
        mocked_redis: FakeRedis,
        functional_session: AsyncSession,
        db_user: User,
        app_settings: AppSettings,
    ) -> None:
        monkeypatch.setattr("src.main.make_admin", make_admin)
        monkeypatch.setattr("src.modules.auth.backends.get_app_settings", lambda: app_settings)
        db_user.is_superuser = True
        db_user.password = User.make_password("test-admin-password")
        await functional_session.commit()
        base = app_settings.admin.base_url
        url = f"{base}/user/clear-notifications/{db_user.id}"
        with TestClient(make_app(settings=app_settings)) as client:
            assert client.post(url, follow_redirects=False).status_code == 302
            login = client.post(
                f"{base}/login",
                data={"email": db_user.email, "password": "test-admin-password"},
                follow_redirects=False,
            )
            assert login.status_code == 302
            await store_feedback(db_user.id, OperationFeedback(message="Copied", level="success"))
            assert client.get(url).status_code == 405
            result = client.post(url, follow_redirects=False)
            assert result.status_code == 303
            assert result.headers["location"].endswith(f"/user/edit/{db_user.id}")
            assert not await stored_notifications(db_user.id)
            assert not await unread_ids(db_user.id)
            edit_page = client.get(result.headers["location"])
            assert edit_page.status_code == 200
            assert url in edit_page.text
            assert "Notifications cleared" in edit_page.text
            mocked_redis.error = RedisConnectionError("offline")
            failed = client.post(url, follow_redirects=True)
            assert "Notification cleanup failed" in failed.text
            assert "offline" not in failed.text

    async def test_task_runs_are_independent_and_foreign_resources_have_no_title(
        self,
        browser_session: BrowserSession,
        db_podcast: Podcast,
        db_user: User,
        functional_session: AsyncSession,
    ) -> None:
        foreign = User(email="foreign@podcast.example", password="hash", is_active=True)
        functional_session.add(foreign)
        await functional_session.flush()
        private_episode = await add_episode(functional_session, foreign, db_podcast)
        task = new_notification(db_user.id, "rss", db_podcast.id, "job")
        await store_notification(task)
        other = new_notification(foreign.id, "rss", db_podcast.id, "other")
        await store_notification(other.model_copy(update={"status": "success"}))
        client = browser_session.client
        url = "/web-api/notifications/"
        assert client.post(url + "open/").json() == []
        assert client.get(url + "count/").json() == 0
        await store_notification(task.model_copy(update={"status": "error"}))
        retry = new_notification(db_user.id, "rss", db_podcast.id, "retry")
        await store_notification(retry)
        assert client.get(url + "count/").json() == 1
        assert client.get(url).json()[0]["title"] == db_podcast.name
        await store_notification(retry.model_copy(update={"status": "success"}))
        items = client.get(url).json()
        assert [item["feedback"]["level"] for item in items] == ["success", "error"]
        assert all(item["unread"] for item in items)
        assert items[1]["id"] == task.id
        assert (
            client.post(
                url,
                json={
                    "message": "Test",
                    "level": "warning",
                    "resource": {"kind": "episode", "id": private_episode.id},
                },
            ).status_code
            == 204
        )
        assert client.get(url).json()[0]["title"] is None

    async def test_open_acknowledges_history_and_resolves_current_titles(
        self,
        browser_session: BrowserSession,
        db_podcast: Podcast,
        db_user: User,
        functional_session: AsyncSession,
    ) -> None:
        client = browser_session.client
        url = "/web-api/notifications/"
        episode = await add_episode(functional_session, db_user, db_podcast)
        for resource in (
            None,
            {"kind": "podcast", "id": db_podcast.id},
            {"kind": "episode", "id": episode.id},
        ):
            response = client.post(
                url, json={"message": "Changes saved.", "level": "success", "resource": resource}
            )
            assert response.status_code == 204

        assert client.get(url + "count/").json() == 3
        assert all(item["unread"] for item in client.get(url).json())
        opened = client.post(url + "open/").json()
        assert [item["title"] for item in opened] == [episode.title, db_podcast.name, None]
        assert all(item["unread"] for item in opened)
        assert client.get(url + "count/").json() == 0
        assert not any(item["unread"] for item in client.post(url + "open/").json())
        await functional_session.delete(episode)
        await functional_session.commit()
        deleted = client.get(url).json()[0]
        assert deleted["title"] is None
        assert deleted["feedback"]["resource"] == opened[0]["feedback"]["resource"]
        html = client.get("/notifications/").text
        assert f"Episode #{episode.id} &lt;deleted&gt;" in html
        assert f'href="/episodes/{episode.id}/"' not in html

    def test_browser_cannot_override_owner_or_write_without_origin(
        self, browser_session: BrowserSession
    ) -> None:
        client = browser_session.client
        url = "/web-api/notifications/"
        payload = {"message": "Copied", "level": "success"}
        assert client.post(url, json=payload | {"owner_id": 42}).status_code == 400
        assert (
            client.post(url, json=payload, headers={"Origin": "https://other.example"}).status_code
            == 403
        )
        assert client.get(url).json() == []


class TestBrowserAuthentication:
    def test_cookie_authenticates_browser_routes_but_not_bearer_api(
        self, browser_session: BrowserSession
    ) -> None:
        client = browser_session.client
        assert client.get("/web-api/podcasts/").status_code == 200
        response = client.get("/api/podcasts/")
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "AUTH_MISSING"
        assert (
            client.get(
                "/api/podcasts/", headers={"Authorization": f"Bearer {browser_session.bearer}"}
            ).status_code
            == 200
        )

    @pytest.mark.parametrize(
        "path",
        [
            "/web-api/podcasts/",
            "/web-api/episodes/",
            "/web-api/progress/",
            "/web-api/notifications/",
            "/podcasts/?fragment=1",
        ],
    )
    def test_missing_cookie_returns_json_without_redirect(
        self, browser_session: BrowserSession, path: str
    ) -> None:
        client = browser_session.client
        client.cookies.clear()
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "AUTH_MISSING"
        assert "location" not in response.headers

    @pytest.mark.parametrize("path", ["/notifications/", "/notifications/count/"])
    def test_htmx_does_not_swap_a_login_page_into_the_drawer(
        self, browser_session: BrowserSession, path: str
    ) -> None:
        client = browser_session.client
        client.cookies.clear()
        response = client.get(path, headers={"HX-Request": "true"}, follow_redirects=False)
        assert response.status_code == 401
        assert "location" not in response.headers

    def test_expired_cookie_returns_json(
        self, browser_session: BrowserSession, db_user: User
    ) -> None:
        cookie, _ = encode_jwt(
            TokenPayload(db_user.id, browser_session.session_id, AuthTokenType.COOKIE),
            browser_session.settings,
            expires_in=-1,
        )
        browser_session.client.cookies.set(
            browser_session.settings.auth.session_cookie_name, cookie
        )
        response = browser_session.client.get("/web-api/episodes/")
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "AUTH_INVALID"

    async def test_inactive_session_returns_json(
        self, browser_session: BrowserSession, functional_session: AsyncSession
    ) -> None:
        session = await functional_session.scalar(
            select(UserSession).where(UserSession.public_id == browser_session.session_id)
        )
        assert session is not None
        session.is_active = False
        await functional_session.commit()
        response = browser_session.client.get("/web-api/podcasts/")
        assert response.status_code == 401
        assert response.headers.get("location") is None

    @pytest.mark.parametrize(
        "origin,ajax",
        [
            (None, True),
            ("null", True),
            ("https://foreign.example", True),
            ("http://testserver.local", False),
        ],
    )
    async def test_cross_site_mutations_do_not_persist(
        self,
        browser_session: BrowserSession,
        functional_session: AsyncSession,
        origin: str | None,
        ajax: bool,
    ) -> None:
        client = browser_session.client
        client.headers.pop("Origin")
        client.headers.pop("X-Requested-With")
        headers = {"Origin": origin} if origin else {}
        if ajax:
            headers["X-Requested-With"] = "XMLHttpRequest"
        response = client.post("/web-api/podcasts/", json={"name": "Forbidden"}, headers=headers)
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "FORBIDDEN"
        assert await functional_session.scalar(select(func.count(Podcast.id))) == 0


class TestBrowserDashboard:
    async def test_home_shows_the_seven_latest_owned_episodes(
        self,
        browser_session: BrowserSession,
        functional_session: AsyncSession,
        functional_engine: AsyncEngine,
        db_user: User,
        db_podcast: Podcast,
    ) -> None:
        start = utcnow()
        episodes = [
            Episode(
                title=f"Dashboard episode {index}",
                source_id=f"dashboard-{index}",
                podcast_id=db_podcast.id,
                owner_id=db_user.id,
                status=EpisodeStatus.DOWNLOADING if index == 7 else EpisodeStatus.PUBLISHED,
                created_at=start + timedelta(minutes=index),
            )
            for index in range(8)
        ]
        other = User(email="dashboard-other@podcast.example", password="hash", is_active=True)
        functional_session.add(other)
        await functional_session.flush()
        foreign_podcast = Podcast(
            name="Foreign dashboard podcast",
            description="",
            publish_id=Podcast.generate_publish_id(),
            owner_id=other.id,
        )
        functional_session.add(foreign_podcast)
        await functional_session.flush()
        foreign_episode = Episode(
            title="Foreign dashboard episode",
            source_id="foreign-dashboard",
            podcast_id=foreign_podcast.id,
            owner_id=other.id,
            created_at=start + timedelta(minutes=8),
        )
        functional_session.add_all([*episodes, foreign_episode])
        await functional_session.commit()

        select_count = 0

        def capture_select(
            _connection: object,
            _cursor: object,
            statement: str,
            *_args: object,
        ) -> None:
            nonlocal select_count
            if statement.lstrip().upper().startswith("SELECT"):
                select_count += 1

        event.listen(functional_engine.sync_engine, "before_cursor_execute", capture_select)
        try:
            cold_response = browser_session.client.get("/")
            cold_select_count = select_count
            select_count = 0
            response = browser_session.client.get("/")
        finally:
            event.remove(functional_engine.sync_engine, "before_cursor_execute", capture_select)

        assert cold_response.status_code == 200
        assert response.status_code == 200
        assert cold_select_count == 5
        assert select_count == 3
        assert db_podcast.name in response.text
        assert foreign_episode.title not in response.text
        assert episodes[0].title not in response.text
        assert response.text.count("data-episode-card") == 7
        assert "/cover/" not in response.text
        positions = [response.text.index(episode.title) for episode in reversed(episodes[1:])]
        assert positions == sorted(positions)
        assert 'data-status="DOWNLOADING"' in response.text

    async def test_dashboard_updates_after_browser_edits_and_worker_file_changes(
        self,
        browser_session: BrowserSession,
        functional_session: AsyncSession,
        db_user: User,
        db_podcast: Podcast,
        mocked_redis: FakeRedis,
    ) -> None:
        client = browser_session.client
        initial = client.get("/")
        assert initial.status_code == 200
        initial_key, initial_summary, ttl = mocked_redis.set_calls[-1]
        assert initial_key == f"dashboard:summary:v2:{db_user.id}"
        assert ttl == 3600
        assert initial_summary["total_episodes"] == 0

        renamed = client.patch(
            f"/web-api/podcasts/{db_podcast.id}/",
            json={"name": "Dashboard renamed"},
        )
        assert renamed.status_code == 200, renamed.text
        assert initial_key not in mocked_redis.content
        assert "Dashboard renamed" in client.get("/").text
        assert mocked_redis.set_calls[-1][0] == initial_key

        created = client.post(
            f"/web-api/podcasts/{db_podcast.id}/episodes/", json={"sourceURL": SOURCE_URL}
        )
        assert created.status_code == 201, created.text
        assert initial_key not in mocked_redis.content
        assert client.get("/").status_code == 200
        assert mocked_redis.set_calls[-1][1]["total_episodes"] == 1

        episode = await functional_session.get(Episode, created.json()["id"])
        assert episode is not None
        task = DownloadEpisodeTask(db_session=functional_session)
        task.file_repository = FileRepository(functional_session, scope=SystemScope.ALL)
        await task._update_files(episode, {"size": 3072})
        assert mocked_redis.content[initial_key]["total_size"] == 0
        await functional_session.commit()
        await task.after_commit()
        assert initial_key not in mocked_redis.content

        mocked_redis.error = RedisConnectionError("Redis unavailable")
        assert format_file_size(3072) in client.get("/").text
        mocked_redis.error = None
        assert format_file_size(3072) in client.get("/").text
        assert mocked_redis.set_calls[-1][1]["total_size"] == 3072

        assert client.delete(f"/web-api/episodes/{episode.id}/").status_code == 204
        assert initial_key not in mocked_redis.content
        assert "No episodes yet" in client.get("/").text
        assert mocked_redis.set_calls[-1][1]["total_episodes"] == 0

    async def test_admin_transfer_invalidates_both_owners(
        self,
        browser_session: BrowserSession,
        functional_session: AsyncSession,
        functional_session_factory: async_sessionmaker[AsyncSession],
        db_user: User,
        db_podcast: Podcast,
        mocked_redis: FakeRedis,
    ) -> None:
        other = User(email="dashboard-transfer@podcast.example", password="hash", is_active=True)
        functional_session.add(other)
        await functional_session.commit()
        other_id, owner_id, podcast_id = other.id, db_user.id, db_podcast.id
        podcast_name = db_podcast.name
        client = browser_session.client
        assert podcast_name in client.get("/").text
        initial_key = mocked_redis.set_calls[-1][0]
        assert initial_key == f"dashboard:summary:v2:{owner_id}"
        other_key = f"dashboard:summary:v2:{other_id}"
        mocked_redis.content[other_key] = {"podcasts": [], "total_episodes": 0, "total_size": 0}
        view = PodcastAdminView()
        view.session_maker = functional_session_factory
        updated = await view.update_model(
            Request({"type": "http"}), str(podcast_id), {"owner": str(other_id)}
        )
        assert updated.owner_id == other_id
        assert {initial_key, other_key}.isdisjoint(mocked_redis.content)
        assert podcast_name not in client.get("/").text


class TestBrowserCovers:
    @pytest.mark.parametrize("kind", ["podcasts", "episodes"])
    async def test_covers_are_private_on_the_cold_and_warm_paths(
        self,
        kind: str,
        browser_session: BrowserSession,
        functional_session: AsyncSession,
        functional_engine: AsyncEngine,
        db_user: User,
        db_podcast: Podcast,
        mocked_storage: FakeStorage,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        browser_session.settings.media_cache_dir = tmp_path
        monkeypatch.setattr(
            "src.modules.services.cover.get_app_settings", lambda: browser_session.settings
        )
        cover = File(
            type=MediaType.IMAGE,
            owner_id=db_user.id,
            path="fixtures/cover.jpg",
            available=True,
            access_token=File.generate_token(),
        )
        mocked_storage.files[cover.path] = b"cover bytes"
        parent = (
            db_podcast
            if kind == "podcasts"
            else await add_episode(functional_session, db_user, db_podcast)
        )
        parent.image = cover
        await functional_session.commit()
        url = f"/{kind}/{parent.id}/cover/"
        client = browser_session.client
        select_count = 0

        def capture_select(
            _connection: object,
            _cursor: object,
            statement: str,
            *_args: object,
        ) -> None:
            nonlocal select_count
            if statement.lstrip().upper().startswith("SELECT"):
                select_count += 1

        event.listen(functional_engine.sync_engine, "before_cursor_execute", capture_select)
        try:
            cold = client.get(url)
            cold_count = select_count
            select_count = 0
            warm = client.get(url)
        finally:
            event.remove(functional_engine.sync_engine, "before_cursor_execute", capture_select)

        assert cold_count == select_count == 1
        assert cold.status_code == warm.status_code == 200
        assert cold.content == warm.content == b"cover bytes"
        assert warm.headers["Content-Type"] == "image/jpeg"
        assert len(mocked_storage.downloads) == 1

        matching = {"If-None-Match": warm.headers["ETag"]}
        conditional = client.get(url, headers=matching)
        if kind == "podcasts":
            assert conditional.status_code == 304
            assert not conditional.content
            assert conditional.headers["Cache-Control"] == "private, no-cache"
            assert conditional.headers["ETag"] == warm.headers["ETag"]
        else:
            assert conditional.status_code == 200
            assert conditional.headers["Cache-Control"] == "private, no-store"

        cookie_name = browser_session.settings.auth.session_cookie_name
        owner_cookie = client.cookies.get(cookie_name)
        assert owner_cookie is not None
        client.cookies.clear()
        missing = client.get(url, headers=matching)
        assert missing.status_code == 404
        assert missing.headers["Cache-Control"] == "private, no-store"

        client.cookies.set(cookie_name, browser_session.bearer)
        wrong_token_type = client.get(url, headers=matching)
        assert wrong_token_type.status_code == 404
        assert wrong_token_type.content == missing.content

        other = User(email="cover-other@podcast.example", password="hash", is_active=True)
        functional_session.add(other)
        await functional_session.flush()
        other_session = str(uuid4())
        other_cookie, expiry = encode_jwt(
            TokenPayload(other.id, other_session, AuthTokenType.COOKIE), browser_session.settings
        )
        functional_session.add(
            UserSession(
                public_id=other_session, user_id=other.id, expired_at=expiry.replace(tzinfo=UTC)
            )
        )
        await functional_session.commit()
        client.cookies.set(cookie_name, other_cookie)
        foreign = client.get(url, headers=matching)
        assert foreign.status_code == 404
        assert foreign.content == missing.content

        client.cookies.set(cookie_name, owner_cookie)
        parent.owner_id = other.id
        await functional_session.commit()
        assert client.get(url, headers=matching).status_code == 404
        parent.owner_id = db_user.id
        cover.available = False
        await functional_session.commit()
        assert client.get(url, headers=matching).status_code == 404
        cover.available = True
        await functional_session.commit()

        session_filter = update(UserSession).where(
            UserSession.public_id == browser_session.session_id
        )
        await functional_session.execute(
            session_filter.values(expired_at=utcnow(skip_tz=False) - timedelta(seconds=1))
        )
        await functional_session.commit()
        assert client.get(url, headers=matching).status_code == 404
        await functional_session.execute(
            session_filter.values(expired_at=utcnow(skip_tz=False) + timedelta(hours=1))
        )
        await functional_session.commit()
        assert client.post("/logout").status_code == 200
        client.cookies.set(cookie_name, owner_cookie)
        assert client.get(url, headers=matching).status_code == 404
        assert len(mocked_storage.downloads) == 1


class TestBrowserPodcasts:
    async def test_create_update_and_delete_persist_owned_fields(
        self, browser_session: BrowserSession, functional_session: AsyncSession, db_user: User
    ) -> None:
        client = browser_session.client
        created = client.post(
            "/web-api/podcasts/", json={"name": "My podcast", "description": "Initial"}
        )
        assert created.status_code == 201, created.text
        data = created.json()
        assert data["download_automatically"] is False
        podcast_id = data["id"]
        podcast = await functional_session.get(Podcast, podcast_id)
        assert podcast is not None
        assert podcast.updated_at is not None
        response = client.patch(
            f"/web-api/podcasts/{podcast_id}/",
            json={"name": "Renamed", "description": "Changed", "download_automatically": True},
        )
        assert response.status_code == 200, response.text
        podcast = await functional_session.get(Podcast, podcast_id)
        assert podcast is not None
        await functional_session.refresh(podcast)
        assert (
            podcast.name,
            podcast.description,
            podcast.download_automatically,
            podcast.owner_id,
        ) == ("Renamed", "Changed", True, db_user.id)
        assert client.delete(f"/web-api/podcasts/{podcast_id}/").status_code == 204
        assert await functional_session.scalar(select(func.count(Podcast.id))) == 0

    @pytest.mark.parametrize("payload", [{"name": " "}, {"name": "x" * 257}, {"name": None}])
    def test_create_invalid_name_returns_structured_error(
        self, browser_session: BrowserSession, payload: dict[str, str | None]
    ) -> None:
        response = browser_session.client.post("/web-api/podcasts/", json=payload)
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "INVALID_PARAMETERS"

    async def test_delete_with_active_episode_rolls_back_all_rows(
        self,
        browser_session: BrowserSession,
        functional_session: AsyncSession,
        db_user: User,
        db_podcast: Podcast,
    ) -> None:
        await add_episode(functional_session, db_user, db_podcast)
        await add_episode(functional_session, db_user, db_podcast, EpisodeStatus.DOWNLOADING)
        response = browser_session.client.delete(f"/web-api/podcasts/{db_podcast.id}/")
        assert response.status_code == 409
        assert await functional_session.scalar(select(func.count(Episode.id))) == 2
        assert await functional_session.scalar(select(func.count(Podcast.id))) == 1

    @pytest.mark.parametrize("method", ["get", "patch", "delete"])
    async def test_foreign_podcast_is_unavailable(
        self,
        browser_session: BrowserSession,
        functional_session: AsyncSession,
        db_podcast: Podcast,
        method: str,
    ) -> None:
        other = User(email="other@podcast.example", password="hash", is_active=True)
        functional_session.add(other)
        await functional_session.flush()
        db_podcast.owner_id = other.id
        await functional_session.commit()
        response = browser_session.client.request(
            method,
            f"/web-api/podcasts/{db_podcast.id}/",
            json={"name": "Changed"} if method == "patch" else None,
        )
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "NOT_FOUND"


class TestBrowserEpisodes:
    @pytest.mark.parametrize("automatic", [False, True])
    async def test_download_regenerates_playable_rss(
        self,
        browser_session: BrowserSession,
        functional_session: AsyncSession,
        db_podcast: Podcast,
        mocked_rq_queue: FakeTaskQueue,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        automatic: bool,
    ) -> None:
        db_podcast.download_automatically = automatic
        await functional_session.commit()
        response = browser_session.client.post(
            f"/web-api/podcasts/{db_podcast.id}/episodes/", json={"sourceURL": SOURCE_URL}
        )
        assert response.status_code == 201, response.text
        episode_id = response.json()["id"]
        if not automatic:
            response = browser_session.client.put(f"/web-api/episodes/{episode_id}/download/")
            assert response.status_code == 200, response.text

        download_entry = next(
            entry
            for entry in mocked_rq_queue.enqueued
            if isinstance(entry.task, DownloadEpisodeTask)
        )
        audio_path = tmp_path / "episode.mp3"
        audio_path.write_bytes(b"audio")
        monkeypatch.setattr(
            DownloadEpisodeTask, "_download_episode", AsyncMock(return_value=audio_path)
        )
        monkeypatch.setattr(DownloadEpisodeTask, "_process_file", AsyncMock())
        monkeypatch.setattr(
            "src.modules.tasks.download.processing_utils.upload_episode",
            AsyncMock(return_value="audio/episode.mp3"),
        )
        monkeypatch.setattr(
            "src.modules.services.storage.StorageS3.get_file_size", AsyncMock(return_value=5)
        )
        monkeypatch.setattr(type(browser_session.settings), "tmp_rss_path", tmp_path)

        assert (
            await download_entry.task._perform_and_run(episode_id=episode_id)
            == TaskResultCode.SUCCESS
        )
        rss_entries = [
            entry for entry in mocked_rq_queue.enqueued if isinstance(entry.task, GenerateRSSTask)
        ]
        assert len(rss_entries) == 1
        assert rss_entries[0].args == (db_podcast.id,)
        assert (
            await rss_entries[0].task._perform_and_run(*rss_entries[0].args)
            == TaskResultCode.SUCCESS
        )

        await functional_session.refresh(db_podcast)
        assert db_podcast.rss_id is not None
        rss_file = await functional_session.get(File, db_podcast.rss_id)
        assert rss_file is not None and rss_file.available and rss_file.size > 0
        assert File.token_is_correct(rss_file.access_token)
        feed = ElementTree.parse(tmp_path / f"{db_podcast.publish_id}.xml")
        [item] = feed.findall("./channel/item")
        assert item.findtext("title") == "New episode"
        assert item.find("enclosure") is not None

    async def test_concurrent_creation_returns_one_episode(
        self,
        browser_session: BrowserSession,
        functional_session: AsyncSession,
        db_podcast: Podcast,
        mocked_rq_queue: FakeTaskQueue,
    ) -> None:
        url = f"/web-api/podcasts/{db_podcast.id}/episodes/"
        responses = await asyncio.gather(
            asyncio.to_thread(browser_session.client.post, url, json={"sourceURL": SOURCE_URL}),
            asyncio.to_thread(browser_session.client.post, url, json={"sourceURL": SOURCE_URL}),
        )
        assert all(response.status_code == 201 for response in responses)
        assert responses[0].json()["id"] == responses[1].json()["id"]
        assert await functional_session.scalar(select(func.count(Episode.id))) == 1
        assert len(mocked_rq_queue.enqueued) == 1

    async def test_failed_cancellation_can_be_retried(
        self,
        browser_session: BrowserSession,
        functional_session: AsyncSession,
        db_user: User,
        db_podcast: Podcast,
        mocked_rq_queue: FakeTaskQueue,
    ) -> None:
        episode = await add_episode(
            functional_session, db_user, db_podcast, EpisodeStatus.DOWNLOADING
        )
        mocked_rq_queue.error = RuntimeError("private queue error")
        url = f"/web-api/episodes/{episode.id}/cancel-downloading/"
        response = browser_session.client.put(url)
        assert response.status_code == 503
        assert "private queue error" not in response.text
        await functional_session.refresh(episode)
        assert episode.status == EpisodeStatus.DOWNLOADING
        mocked_rq_queue.error = None
        assert browser_session.client.put(url).json()["status"] == "CANCELING"

    @pytest.mark.parametrize("payload", [{"title": None}, {"title": " "}, {}])
    async def test_invalid_edit_does_not_change_episode(
        self,
        browser_session: BrowserSession,
        functional_session: AsyncSession,
        db_user: User,
        db_podcast: Podcast,
        payload: dict[str, str | None],
    ) -> None:
        episode = await add_episode(functional_session, db_user, db_podcast)
        response = browser_session.client.patch(f"/web-api/episodes/{episode.id}/", json=payload)
        assert response.status_code == 400
        await functional_session.refresh(episode)
        assert episode.title == "Original"

    async def test_filtered_pagination_uses_audio_size_and_status(
        self, functional_session: AsyncSession, db_user: User, db_podcast: Podcast
    ) -> None:
        small = await add_episode(functional_session, db_user, db_podcast)
        large = await add_episode(functional_session, db_user, db_podcast, EpisodeStatus.ERROR)
        audio = File(
            type=MediaType.AUDIO,
            owner_id=db_user.id,
            size=2 * 1024 * 1024,
            available=False,
            path="",
            access_token="test",
        )
        functional_session.add(audio)
        await functional_session.flush()
        large.audio_id = audio.id
        await functional_session.commit()
        repository = EpisodeRepository(functional_session, scope=OwnerScope(db_user.id))
        items, total = await repository.all_paginated(
            statuses="ERROR",
            search="Original",
            podcast__name=db_podcast.name,
            audio__size__gte=1024 * 1024,
        )
        assert total == 1
        assert [item.id for item in items] == [large.id]
        assert small.id != large.id

    @pytest.mark.parametrize("automatic", [False, True])
    async def test_create_obeys_autodownload_and_reuses_existing_episode(
        self,
        browser_session: BrowserSession,
        functional_session: AsyncSession,
        db_podcast: Podcast,
        automatic: bool,
        mocked_rq_queue: FakeTaskQueue,
    ) -> None:
        db_podcast.download_automatically = automatic
        await functional_session.commit()
        url = f"/web-api/podcasts/{db_podcast.id}/episodes/"
        first = browser_session.client.post(url, json={"sourceURL": SOURCE_URL})
        assert first.status_code == 201, first.text
        second = browser_session.client.post(url, json={"sourceURL": SOURCE_URL})
        assert second.status_code == 201, second.text
        assert second.json()["id"] == first.json()["id"]
        assert first.json()["status"] == ("DOWNLOADING" if automatic else "NEW")
        if automatic:
            progress = browser_session.client.get(
                f"/web-api/progress/?episode_id={first.json()['id']}"
            ).json()
            assert progress["progressItems"][0]["status"] == "DL_PENDING"
        persisted = await functional_session.get(Episode, first.json()["id"])
        assert persisted is not None
        assert File.token_is_correct(persisted.audio.access_token)
        assert File.token_is_correct(persisted.image.access_token)
        assert await functional_session.scalar(select(func.count(Episode.id))) == 1
        assert len(mocked_rq_queue.enqueued) == (2 if automatic else 1)

    async def test_update_download_cancel_and_delete_state_transitions(
        self,
        browser_session: BrowserSession,
        functional_session: AsyncSession,
        db_user: User,
        db_podcast: Podcast,
        mocked_rq_queue: FakeTaskQueue,
        mocked_redis: FakeRedis,
    ) -> None:
        episode = await add_episode(functional_session, db_user, db_podcast)
        client = browser_session.client
        url = f"/web-api/episodes/{episode.id}/"
        response = client.patch(
            url, json={"title": "Edited", "author": "New author", "description": "Changed"}
        )
        assert response.status_code == 200, response.text
        await functional_session.refresh(episode)
        assert (episode.title, episode.author, episode.description) == (
            "Edited",
            "New author",
            "Changed",
        )
        await functional_session.refresh(episode, ["audio"])
        key = episode.audio_filename.partition(".")[0]
        mocked_redis.content[key] = {
            "event_key": key,
            "status": "DL_EPISODE_UPLOADING",
            "processed_bytes": 100,
            "total_bytes": 100,
        }
        assert client.put(url + "download/").json()["status"] == "DOWNLOADING"
        progress = client.get(f"/web-api/progress/?episode_id={episode.id}").json()
        assert progress["progressItems"][0]["status"] == "DL_PENDING"
        assert progress["progressItems"][0]["completed"] == 0
        assert client.put(url + "download/").status_code == 409
        assert len(mocked_rq_queue.enqueued) == 1
        assert client.delete(url).status_code == 409
        cancelled = client.put(url + "cancel-downloading/")
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["status"] == "CANCELING"
        assert len(mocked_rq_queue.cancelled) == 2
        assert mocked_redis.published
        assert client.put(url + "cancel-downloading/").status_code == 409
        await functional_session.refresh(episode)
        episode.status = EpisodeStatus.NEW
        await functional_session.commit()
        assert client.delete(url).status_code == 204
        assert await functional_session.scalar(select(func.count(Episode.id))) == 0

    async def test_download_queue_failure_can_be_retried(
        self,
        browser_session: BrowserSession,
        functional_session: AsyncSession,
        db_user: User,
        db_podcast: Podcast,
        mocked_rq_queue: FakeTaskQueue,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        episode = await add_episode(functional_session, db_user, db_podcast)
        mocked_rq_queue.error = RuntimeError("private queue detail")
        url = f"/web-api/episodes/{episode.id}/download/"
        response = browser_session.client.put(url)
        assert response.status_code == 503
        assert "private queue detail" not in response.text
        assert f"Unable to enqueue processing for episode {episode.id}" in caplog.text
        assert "RuntimeError: private queue detail" in caplog.text
        await functional_session.refresh(episode)
        assert episode.status == EpisodeStatus.ERROR
        mocked_rq_queue.error = None
        assert browser_session.client.put(url).status_code == 200

    async def test_creation_queue_failure_keeps_one_recoverable_episode(
        self,
        browser_session: BrowserSession,
        functional_session: AsyncSession,
        db_podcast: Podcast,
        mocked_rq_queue: FakeTaskQueue,
    ) -> None:
        db_podcast.download_automatically = True
        await functional_session.commit()
        mocked_rq_queue.error = RuntimeError("queue unavailable")
        response = browser_session.client.post(
            f"/web-api/podcasts/{db_podcast.id}/episodes/", json={"sourceURL": SOURCE_URL}
        )
        assert response.status_code == 503, response.text
        episode_id = response.json()["error"]["details"]["episode_id"]
        episode = await functional_session.get(Episode, episode_id)
        assert episode is not None and episode.status == EpisodeStatus.ERROR
        assert await functional_session.scalar(select(func.count(Episode.id))) == 1

    @pytest.mark.parametrize("payload", [{"sourceURL": " "}, {}, {"sourceURL": "unsupported"}])
    def test_invalid_source_returns_structured_error(
        self, browser_session: BrowserSession, db_podcast: Podcast, payload: dict[str, str]
    ) -> None:
        response = browser_session.client.post(
            f"/web-api/podcasts/{db_podcast.id}/episodes/", json=payload
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "INVALID_PARAMETERS"

    @pytest.mark.parametrize("htmx", [False, True])
    async def test_youtube_rejection_explains_why_the_episode_was_not_added(
        self,
        browser_session: BrowserSession,
        functional_session: AsyncSession,
        db_podcast: Podcast,
        mocked_media_source: FakeMediaSource,
        htmx: bool,
    ) -> None:
        mocked_media_source.media_info[SOURCE_URL] = (
            "Sign in to confirm you're not a bot. Internal provider detail.",
            None,
        )
        client = browser_session.client
        if htmx:
            response = client.post(
                f"/podcasts/{db_podcast.id}/episodes/create/",
                data={"sourceURL": SOURCE_URL},
                headers={"HX-Request": "true"},
            )
        else:
            response = client.post(
                f"/web-api/podcasts/{db_podcast.id}/episodes/", json={"sourceURL": SOURCE_URL}
            )

        assert response.status_code == 424, response.text
        assert response.json()["error"]["code"] == "SOURCE_UNAVAILABLE"
        assert (
            "YouTube asked the server to verify it is not a bot"
            in response.json()["error"]["message"]
        )
        assert "Internal provider detail" not in response.text
        assert await functional_session.scalar(select(func.count(Episode.id))) == 0

    @pytest.mark.parametrize(
        "suffix,method",
        [
            ("", "get"),
            ("", "patch"),
            ("", "delete"),
            ("download/", "put"),
            ("cancel-downloading/", "put"),
        ],
    )
    async def test_foreign_episode_is_unavailable(
        self,
        browser_session: BrowserSession,
        functional_session: AsyncSession,
        db_podcast: Podcast,
        suffix: str,
        method: str,
    ) -> None:
        other = User(email="episode-other@podcast.example", password="hash", is_active=True)
        functional_session.add(other)
        await functional_session.commit()
        episode = await add_episode(functional_session, other, db_podcast)
        response = browser_session.client.request(
            method,
            f"/web-api/episodes/{episode.id}/{suffix}",
            json={"title": "Forbidden"} if method == "patch" else None,
        )
        assert response.status_code == 404, response.text


class TestBrowserCoverRefresh:
    async def test_only_owner_can_enqueue_and_errors_do_not_enqueue(
        self,
        browser_session: BrowserSession,
        functional_session: AsyncSession,
        db_user: User,
        db_podcast: Podcast,
        mocked_rq_queue: FakeTaskQueue,
    ) -> None:
        episode = await add_episode(functional_session, db_user, db_podcast)
        image = File(
            owner_id=db_user.id,
            type=MediaType.IMAGE,
            path="images/old.jpg",
            source_url="https://example.test/cover.jpg",
            access_token=File.generate_token(),
            size=10,
            available=True,
        )
        functional_session.add(image)
        await functional_session.flush()
        episode.image_id = image.id
        other = User(email="cover-other@podcast.example", password="hash", is_active=True)
        functional_session.add(other)
        await functional_session.commit()
        foreign = await add_episode(functional_session, other, db_podcast)
        foreign.image_id = image.id
        await functional_session.commit()
        client = browser_session.client

        assert client.post(f"/episodes/{foreign.id}/cover/refresh/").status_code == 404
        assert not mocked_rq_queue.enqueued
        response = client.post(f"/episodes/{episode.id}/cover/refresh/")
        assert response.status_code == 202, response.text
        job = mocked_rq_queue.enqueued[-1]
        assert isinstance(job.task, DownloadEpisodeImageTask)
        assert job.kwargs["episode_id"] == episode.id
        assert job.kwargs["force"] is True

        mocked_rq_queue.error = RuntimeError("private queue detail")
        failure = client.post(f"/episodes/{episode.id}/cover/refresh/")
        assert failure.status_code == 503
        assert "private queue detail" not in failure.text
        assert len(mocked_rq_queue.enqueued) == 1
        client.cookies.clear()
        unauthenticated = client.post(
            f"/episodes/{episode.id}/cover/refresh/", follow_redirects=False
        )
        assert unauthenticated.status_code == 302
        assert unauthenticated.headers["location"] == "/login"
        assert len(mocked_rq_queue.enqueued) == 1

    async def test_cross_origin_refresh_is_rejected(
        self,
        browser_session: BrowserSession,
        db_podcast: Podcast,
        db_user: User,
        functional_session: AsyncSession,
        mocked_rq_queue: FakeTaskQueue,
    ) -> None:
        episode = await add_episode(functional_session, db_user, db_podcast)
        response = browser_session.client.post(
            f"/episodes/{episode.id}/cover/refresh/",
            headers={"Origin": "https://foreign.example"},
        )
        assert response.status_code == 403
        assert not mocked_rq_queue.enqueued


class TestBrowserProgressAndRSS:
    async def test_worker_progress_targets_and_stream_snapshot_are_owner_scoped(
        self, functional_session: AsyncSession, db_user: User, db_podcast: Podcast
    ) -> None:
        own = await add_episode(functional_session, db_user, db_podcast, EpisodeStatus.DOWNLOADING)
        other = User(email="progress-other@podcast.example", password="hash", is_active=True)
        functional_session.add(other)
        await functional_session.flush()
        other_podcast = Podcast(
            name="Other progress podcast",
            description="",
            publish_id=Podcast.generate_publish_id(),
            owner_id=other.id,
        )
        functional_session.add(other_podcast)
        await functional_session.commit()
        foreign = await add_episode(functional_session, other, other_podcast)
        foreign.source_id = own.source_id
        await functional_session.commit()

        owned = EpisodeRepository(functional_session, scope=OwnerScope(db_user.id))
        snapshot = await owned.stream_episodes({foreign.id}, include_active=True)
        assert [(item.id, item.status) for item in snapshot] == [(own.id, "DOWNLOADING")]
        assert snapshot[0].download_key == own.audio_filename.partition(".")[0]

        worker = EpisodeRepository(functional_session, scope=SystemScope.ALL)
        targets = await worker.update_progress_status(
            {"source_id": own.source_id, "source_type": own.source_type},
            status=EpisodeStatus.ERROR,
        )
        assert targets == {(db_user.id, own.id), (other.id, foreign.id)}
        await functional_session.commit()
        snapshot = await owned.stream_episodes({own.id, foreign.id}, include_active=False)
        assert [(item.id, item.status, item.download_key) for item in snapshot] == [
            (own.id, "ERROR", None)
        ]

    async def test_progress_handles_unknown_size_and_stale_redis(
        self,
        browser_session: BrowserSession,
        functional_session: AsyncSession,
        db_user: User,
        db_podcast: Podcast,
        mocked_redis: FakeRedis,
    ) -> None:
        episode = await add_episode(
            functional_session, db_user, db_podcast, EpisodeStatus.DOWNLOADING
        )
        key = episode.audio_filename.partition(".")[0]
        mocked_redis.content[key] = {
            "event_key": key,
            "status": "DL_EPISODE_DOWNLOADING",
            "processed_bytes": 10,
            "total_bytes": 0,
        }
        response = browser_session.client.get(f"/web-api/progress/?episode_id={episode.id}")
        assert response.status_code == 200, response.text
        assert response.json()["progressItems"][0]["completed"] == 0
        episode.status = EpisodeStatus.ERROR
        await functional_session.commit()
        item = browser_session.client.get(f"/web-api/progress/?episode_id={episode.id}").json()[
            "progressItems"
        ][0]
        assert item["status"] == "ERROR"
        assert item["current_file_size"] == 0

    @pytest.mark.parametrize(
        "suffix,method", [("rss-task/", "get"), ("generate-rss/", "put"), ("episodes/", "post")]
    )
    async def test_foreign_podcast_tasks_and_creation_are_unavailable(
        self,
        browser_session: BrowserSession,
        functional_session: AsyncSession,
        db_podcast: Podcast,
        mocked_rq_queue: FakeTaskQueue,
        suffix: str,
        method: str,
    ) -> None:
        other = User(email="rss-other@podcast.example", password="hash", is_active=True)
        functional_session.add(other)
        await functional_session.flush()
        db_podcast.owner_id = other.id
        await functional_session.commit()
        response = browser_session.client.request(
            method,
            f"/web-api/podcasts/{db_podcast.id}/{suffix}",
            json={"sourceURL": SOURCE_URL} if method == "post" else None,
        )
        assert response.status_code == 404, response.text
        assert not mocked_rq_queue.enqueued

    def test_rss_queue_failure_returns_safe_error(
        self,
        browser_session: BrowserSession,
        db_podcast: Podcast,
        mocked_rq_queue: FakeTaskQueue,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        mocked_rq_queue.error = RuntimeError("private queue detail")
        response = browser_session.client.put(f"/web-api/podcasts/{db_podcast.id}/generate-rss/")
        assert response.status_code == 503
        assert "private queue detail" not in response.text
        assert f"Unable to enqueue RSS generation for podcast {db_podcast.id}" in caplog.text
        assert "RuntimeError: private queue detail" in caplog.text

    def test_mismatched_rss_job_is_not_reported(
        self, browser_session: BrowserSession, db_podcast: Podcast, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        job = create_autospec(Job, instance=True, spec_set=True)
        job.id = GenerateRSSTask.get_job_id(db_podcast.id)
        job.args = (db_podcast.id + 1,)
        monkeypatch.setattr(
            podcasts_operations.Job, "fetch", create_autospec(Job.fetch, return_value=job)
        )
        response = browser_session.client.get(f"/web-api/podcasts/{db_podcast.id}/rss-task/")
        assert response.json()["status"] == "unknown"

    async def test_progress_reports_terminal_db_status(
        self,
        browser_session: BrowserSession,
        functional_session: AsyncSession,
        db_user: User,
        db_podcast: Podcast,
    ) -> None:
        episode = await add_episode(
            functional_session, db_user, db_podcast, EpisodeStatus.PUBLISHED
        )
        response = browser_session.client.get(f"/web-api/progress/?episode_id={episode.id}")
        assert response.status_code == 200, response.text
        item = response.json()["progressItems"][0]
        assert item["status"] == "PUBLISHED"
        assert item["completed"] == 100
        assert browser_session.client.get("/web-api/progress/").json() == {"progressItems": []}

    def test_rss_start_enqueues_the_owned_podcast(
        self, browser_session: BrowserSession, db_podcast: Podcast, mocked_rq_queue: FakeTaskQueue
    ) -> None:
        response = browser_session.client.put(f"/web-api/podcasts/{db_podcast.id}/generate-rss/")
        assert response.status_code == 200, response.text
        first_id = response.json()["job_id"]
        assert first_id == mocked_rq_queue.enqueued[-1].kwargs["job_id"]
        assert mocked_rq_queue.enqueued[-1].args == (db_podcast.id,)
        second = browser_session.client.put(f"/web-api/podcasts/{db_podcast.id}/generate-rss/")
        assert second.status_code == 200
        assert second.json()["job_id"] != first_id

    @pytest.mark.parametrize(
        "state,outcome,expected",
        [
            ("queued", None, "queued"),
            ("started", None, "running"),
            ("finished", TaskResultCode.SUCCESS, "success"),
            ("finished", TaskResultCode.ERROR, "error"),
            ("failed", None, "error"),
        ],
    )
    def test_rss_status_checks_task_result(
        self,
        browser_session: BrowserSession,
        db_podcast: Podcast,
        monkeypatch: pytest.MonkeyPatch,
        state: str,
        outcome: TaskResultCode | None,
        expected: str,
    ) -> None:
        job = create_autospec(Job, instance=True, spec_set=True)
        job.id = GenerateRSSTask.get_job_id(db_podcast.id)
        job.args = (db_podcast.id,)
        job.get_status.return_value = state
        job.return_value.return_value = outcome
        monkeypatch.setattr(
            podcasts_operations.Job, "fetch", create_autospec(Job.fetch, return_value=job)
        )
        response = browser_session.client.get(f"/web-api/podcasts/{db_podcast.id}/rss-task/")
        assert response.status_code == 200, response.text
        assert response.json()["status"] == expected
        assert bool(response.json()["error"]) == (expected == "error")

    def test_missing_rss_job_is_unknown(
        self, browser_session: BrowserSession, db_podcast: Podcast, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            podcasts_operations.Job,
            "fetch",
            create_autospec(Job.fetch, side_effect=NoSuchJobError("missing")),
        )
        response = browser_session.client.get(f"/web-api/podcasts/{db_podcast.id}/rss-task/")
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "unknown"
