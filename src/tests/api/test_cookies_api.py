"""Functional PostgreSQL coverage for episode, media and cookie API workflows."""

from collections.abc import Generator
from pathlib import Path
from datetime import UTC, datetime, timedelta
from html import unescape
import re
from typing import NamedTuple
from unittest.mock import AsyncMock, Mock

import pytest
from litestar.middleware import AuthenticationResult
from litestar.testing import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.modules.common.constants import SourceType
from src.main import PodcastApp, make_app
from src.modules.db.models import Episode, File, Podcast, User
from src.modules.db.models.media import MediaType
from src.modules.db.models.podcasts import EpisodeStatus
from src.modules.db.models.users import UserAccessToken, UserIP
from src.modules.db.models.podcasts import Cookie
from src.modules.db.utils import cookie_file_ctx
from src.modules.services.progress_events import ProgressStatusChanged, owner_progress_channel
from src.modules.services.encryption import SensitiveData
from src.modules.utils.common import SourceMediaInfo
from src.modules.utils.common import utcnow
from src.settings.db import get_redis_settings
from src.tests.conftest import _make_settings
from src.tests.fakes import (
    FakeLifecycle,
    FakeMediaProcessor,
    FakeMediaSource,
    FakeRedis,
    FakeStorage,
    FakeTaskQueue,
)
from src.tests.helpers import assert_error_response

pytestmark = pytest.mark.usefixtures("use_functional_session_factory")


class AudioMetadata(NamedTuple):
    duration: int
    title: str | None = None
    artist: str | None = None


@pytest.fixture
def profile_client(
    db_user: User,
    mocked_app_lifecycle: FakeLifecycle,
    mocked_rq_queue: FakeTaskQueue,
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[TestClient[PodcastApp], None, None]:
    """Use a signed-in browser against the functional database."""

    async def authenticate_as_db_user(_: object, __: object) -> AuthenticationResult:
        return AuthenticationResult(user=db_user, auth=None)

    monkeypatch.setattr(
        "src.modules.auth.middlewares.WebAuthMiddleware.authenticate_request",
        authenticate_as_db_user,
    )
    with TestClient(
        app=make_app(settings=_make_settings(api_debug_mode=True)), raise_server_exceptions=False
    ) as client:
        yield client


@pytest.fixture
def episode_api_client(
    db_user: User,
    mocked_app_lifecycle: FakeLifecycle,
    mocked_rq_queue: FakeTaskQueue,
    mocked_storage: FakeStorage,
    mocked_redis: FakeRedis,
    mocked_media_source: FakeMediaSource,
    mocked_media_processor: FakeMediaProcessor,
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[
    tuple[TestClient[PodcastApp], FakeTaskQueue, FakeStorage, FakeMediaSource], None, None
]:
    """Build an app whose API works against isolated PostgreSQL and stateful fakes."""
    mocked_media_processor.metadata = AudioMetadata(duration=42, title="Upload")

    async def authenticate_as_db_user(_: object, __: object) -> AuthenticationResult:
        return AuthenticationResult(user=db_user, auth=None)

    monkeypatch.setattr(
        "src.modules.auth.middlewares.APIAuthMiddleware.authenticate_request",
        authenticate_as_db_user,
    )
    app = make_app(settings=_make_settings(api_debug_mode=True))
    with TestClient(app=app, raise_server_exceptions=False) as client:
        yield client, mocked_rq_queue, mocked_storage, mocked_media_source


async def _create_podcast(session: AsyncSession, user: User, *, automatic: bool = False) -> Podcast:
    podcast = Podcast(
        publish_id=Podcast.generate_publish_id(),
        name="Functional podcast",
        description="Functional description",
        download_automatically=automatic,
        owner_id=user.id,
    )
    session.add(podcast)
    await session.commit()
    await session.refresh(podcast)
    return podcast


async def _create_episode(
    session: AsyncSession,
    user: User,
    podcast: Podcast,
    *,
    status: EpisodeStatus = EpisodeStatus.NEW,
    source_type: SourceType = SourceType.UPLOAD,
    cookie_id: int | None = None,
) -> Episode:
    episode = Episode(
        title="Functional episode",
        source_id=f"source-{podcast.id}-{status}",
        source_type=source_type,
        podcast_id=podcast.id,
        owner_id=user.id,
        watch_url="https://example.test/watch",
        length=30,
        status=status,
        cookie_id=cookie_id,
    )
    session.add(episode)
    await session.commit()
    await session.refresh(episode)
    return episode


class TestPodcastEpisodeCreateAPI:
    @pytest.mark.parametrize("thumbnail", ["https://i.ytimg.com/vi/abcDEF12345/hqdefault.jpg", ""])
    async def test_youtube_fallback_creates_draft_without_auto_download(
        self,
        episode_api_client: tuple[
            TestClient[PodcastApp], FakeTaskQueue, FakeStorage, FakeMediaSource
        ],
        db_user: User,
        functional_session: AsyncSession,
        thumbnail: str,
    ) -> None:
        client, queue, _, source = episode_api_client
        podcast = await _create_podcast(functional_session, db_user, automatic=True)
        url = "https://www.youtube.com/watch?v=abcDEF12345"
        source.oembed_info[url] = SourceMediaInfo(
            watch_url=url,
            source_id="abcDEF12345",
            description=None,
            thumbnail_url=thumbnail,
            title="Fallback title",
            author="Channel",
            length=0,
            chapters=[],
        )

        response = client.post(f"/api/podcasts/{podcast.id}/episodes/", json={"sourceURL": url})

        assert response.status_code == 201, response.text
        assert response.json()["metadata_only"] is True
        assert response.json()["status"] == "NEW"
        assert response.json()["description"] is None
        functional_session.expire_all()
        episode = await functional_session.get(Episode, response.json()["id"])
        assert episode is not None
        assert episode.status == EpisodeStatus.NEW
        assert episode.title == "Fallback title"
        assert episode.watch_url == url
        audio = await functional_session.get(File, episode.audio_id)
        image = await functional_session.get(File, episode.image_id)
        assert audio is not None and not audio.available and audio.source_url == url
        assert image is not None and image.source_url == thumbnail
        assert [entry.task.__class__.__name__ for entry in queue.enqueued] == (
            ["DownloadEpisodeImageTask"] if thumbnail else []
        )

    async def test_get_list__owned_podcast__excludes_other_podcast_episodes(
        self,
        episode_api_client: tuple[
            TestClient[PodcastApp], FakeTaskQueue, FakeStorage, FakeMediaSource
        ],
        db_user: User,
        functional_session: AsyncSession,
    ) -> None:
        client, _, _, _ = episode_api_client
        podcast = await _create_podcast(functional_session, db_user)
        episode = await _create_episode(functional_session, db_user, podcast)
        other_user = User(email="other@podcast.dev", password="hashed", is_active=True)
        functional_session.add(other_user)
        await functional_session.commit()
        other_podcast = await _create_podcast(functional_session, other_user)
        await _create_episode(functional_session, other_user, other_podcast)

        response = client.get(f"/api/podcasts/{podcast.id}/episodes/")

        assert response.status_code == 200, response.text
        assert response.json()["total"] == 1
        assert [item["id"] for item in response.json()["items"]] == [episode.id]

    async def test_get_list__foreign_podcast__fail(
        self,
        episode_api_client: tuple[
            TestClient[PodcastApp], FakeTaskQueue, FakeStorage, FakeMediaSource
        ],
        functional_session: AsyncSession,
    ) -> None:
        client, _, _, _ = episode_api_client
        other_user = User(email="other@podcast.dev", password="hashed", is_active=True)
        functional_session.add(other_user)
        await functional_session.commit()
        podcast = await _create_podcast(functional_session, other_user)

        response = client.get(f"/api/podcasts/{podcast.id}/episodes/")

        assert_error_response(
            response,
            status_code=404,
            code="NOT_FOUND",
            details=f"Podcast with id {podcast.id} not found",
        )

    async def test_create_from_url__foreign_cached_source_and_extraction_failure__does_not_reuse(
        self,
        episode_api_client: tuple[
            TestClient[PodcastApp], FakeTaskQueue, FakeStorage, FakeMediaSource
        ],
        db_user: User,
        functional_session: AsyncSession,
    ) -> None:
        """A source cached by another owner must not become this user's fallback media."""
        client, queue, _, source = episode_api_client
        podcast = await _create_podcast(functional_session, db_user)
        foreign_user = User(email="other@podcast.dev", password="hashed", is_active=True)
        functional_session.add(foreign_user)
        await functional_session.commit()
        foreign_podcast = await _create_podcast(functional_session, foreign_user)
        foreign_episode = await _create_episode(
            functional_session,
            foreign_user,
            foreign_podcast,
            source_type=SourceType.YOUTUBE,
        )
        foreign_episode.source_id = "abcDEF12345"
        foreign_audio = File(
            type=MediaType.AUDIO,
            path="audio/foreign.mp3",
            size=128,
            owner_id=foreign_user.id,
            access_token=File.generate_token(),
        )
        foreign_image = File(
            type=MediaType.IMAGE,
            path="image/foreign.jpg",
            size=64,
            owner_id=foreign_user.id,
            access_token=File.generate_token(),
        )
        functional_session.add_all((foreign_audio, foreign_image))
        await functional_session.flush()
        foreign_episode.audio_id = foreign_audio.id
        foreign_episode.image_id = foreign_image.id
        await functional_session.commit()

        response = client.post(
            f"/api/podcasts/{podcast.id}/episodes/",
            json={"sourceURL": "https://www.youtube.com/watch?v=abcDEF12345"},
        )

        assert_error_response(response, status_code=424, code="SOURCE_UNAVAILABLE")
        assert source.extractions == [("https://www.youtube.com/watch?v=abcDEF12345", False)]
        assert queue.enqueued == []
        functional_session.expire_all()
        episodes = list((await functional_session.scalars(select(Episode))).all())
        files = list((await functional_session.scalars(select(File))).all())
        assert [episode.id for episode in episodes] == [foreign_episode.id]
        assert [file.owner_id for file in files] == [foreign_user.id, foreign_user.id]

    async def test_create_from_url__automatic_podcast__persists_and_enqueues_tasks(
        self,
        episode_api_client: tuple[
            TestClient[PodcastApp], FakeTaskQueue, FakeStorage, FakeMediaSource
        ],
        db_user: User,
        functional_session: AsyncSession,
    ) -> None:
        client, queue, _, source = episode_api_client
        podcast = await _create_podcast(functional_session, db_user, automatic=True)
        url = "https://www.youtube.com/watch?v=abcDEF12345"
        source.media_info[url] = (
            "OK",
            SourceMediaInfo(
                watch_url=url,
                source_id="abcDEF12345",
                description="Description",
                thumbnail_url="https://images.test/cover.jpg",
                title="Episode title",
                author="Author",
                length=123,
                chapters=[],
            ),
        )

        response = client.post(
            f"/api/podcasts/{podcast.id}/episodes/", json={"sourceURL": f" {url} "}
        )

        assert response.status_code == 201, response.text
        episode_id = response.json()["id"]
        functional_session.expire_all()
        episode = await functional_session.get(Episode, episode_id)
        assert episode is not None
        assert episode.status == EpisodeStatus.DOWNLOADING
        assert episode.owner_id == db_user.id
        assert len(queue.enqueued) == 2
        assert [entry.task.__class__.__name__ for entry in queue.enqueued] == [
            "DownloadEpisodeTask",
            "DownloadEpisodeImageTask",
        ]
        assert source.extractions == [(url, False)]


class TestUploadedEpisodeAPI:
    async def test_create__repeated_payload__is_idempotent_and_persists_audio_and_cover(
        self,
        episode_api_client: tuple[
            TestClient[PodcastApp], FakeTaskQueue, FakeStorage, FakeMediaSource
        ],
        db_user: User,
        functional_session: AsyncSession,
    ) -> None:
        client, queue, _, _ = episode_api_client
        podcast = await _create_podcast(functional_session, db_user)
        payload = {
            "path": "tmp/audio.mp3",
            "size": 2048,
            "hash": "audiohash",
            "name": "episode.mp3",
            "meta": {"duration": 15, "album": "Album", "track": 3},
            "cover": {"path": "tmp/cover.jpg", "hash": "coverhash", "size": 128},
        }

        created = client.post(f"/api/podcasts/{podcast.id}/episodes/uploaded/", json=payload)
        repeated = client.post(f"/api/podcasts/{podcast.id}/episodes/uploaded/", json=payload)

        assert created.status_code == 201, created.text
        assert repeated.status_code == 201, repeated.text
        assert created.json()["id"] == repeated.json()["id"]
        functional_session.expire_all()
        episodes = list((await functional_session.scalars(select(Episode))).all())
        files = list((await functional_session.scalars(select(File))).all())
        assert len(episodes) == 1
        assert episodes[0].audio_id is not None and episodes[0].image_id is not None
        assert {file.type for file in files} == {MediaType.AUDIO, MediaType.IMAGE}
        assert len(queue.enqueued) == 1
        assert queue.enqueued[0].task.__class__.__name__ == "UploadedEpisodeTask"

    async def test_get_uploaded__owned_file__returns_metadata(
        self,
        episode_api_client: tuple[
            TestClient[PodcastApp], FakeTaskQueue, FakeStorage, FakeMediaSource
        ],
        db_user: User,
        functional_session: AsyncSession,
    ) -> None:
        client, _, _, _ = episode_api_client
        podcast = await _create_podcast(functional_session, db_user)
        audio = File(
            type=MediaType.AUDIO,
            path="tmp/audio.mp3",
            size=42,
            hash="audiohash",
            owner_id=db_user.id,
            access_token=File.generate_token(),
        )
        functional_session.add(audio)
        await functional_session.commit()

        response = client.get(f"/api/podcasts/{podcast.id}/episodes/uploaded/audiohash/")

        assert response.status_code == 200, response.text
        assert response.json()["id"] == audio.id
        assert response.json()["hash"] == "audiohash"

    async def test_get_uploaded__missing_hash__fail(
        self,
        episode_api_client: tuple[
            TestClient[PodcastApp], FakeTaskQueue, FakeStorage, FakeMediaSource
        ],
        db_user: User,
        functional_session: AsyncSession,
    ) -> None:
        client, _, _, _ = episode_api_client
        podcast = await _create_podcast(functional_session, db_user)

        response = client.get(f"/api/podcasts/{podcast.id}/episodes/uploaded/missinghash/")

        assert_error_response(
            response,
            status_code=404,
            code="NOT_FOUND",
            details="Uploaded episode file with hash missinghash not found",
        )


class TestEpisodeLifecycleAPI:
    async def test_get_list__owned_episodes__is_paginated(
        self,
        episode_api_client: tuple[
            TestClient[PodcastApp], FakeTaskQueue, FakeStorage, FakeMediaSource
        ],
        db_user: User,
        functional_session: AsyncSession,
    ) -> None:
        client, _, _, _ = episode_api_client
        podcast = await _create_podcast(functional_session, db_user)
        first = await _create_episode(functional_session, db_user, podcast)
        second = await _create_episode(functional_session, db_user, podcast)
        second.source_id = "second-episode"
        await functional_session.commit()

        response = client.get("/api/episodes/?limit=1&offset=1&order_by=id")

        assert response.status_code == 200, response.text
        assert response.json()["total"] == 2
        assert [item["id"] for item in response.json()["items"]] == [second.id]
        assert first.id != second.id

    async def test_get_details__episode_with_chapters__returns_chapters(
        self,
        episode_api_client: tuple[
            TestClient[PodcastApp], FakeTaskQueue, FakeStorage, FakeMediaSource
        ],
        db_user: User,
        functional_session: AsyncSession,
    ) -> None:
        client, _, _, _ = episode_api_client
        podcast = await _create_podcast(functional_session, db_user)
        episode = await _create_episode(functional_session, db_user, podcast)
        episode.chapters = [{"title": "Start", "start": 0, "end": 10}]
        await functional_session.commit()

        response = client.get(f"/api/episodes/{episode.id}/")

        assert response.status_code == 200, response.text
        assert response.json()["chapters"] == [{"title": "Start", "start": 0, "end": 10}]

    async def test_update__empty_payload__fail_without_mutation(
        self,
        episode_api_client: tuple[
            TestClient[PodcastApp], FakeTaskQueue, FakeStorage, FakeMediaSource
        ],
        db_user: User,
        functional_session: AsyncSession,
    ) -> None:
        client, _, _, _ = episode_api_client
        podcast = await _create_podcast(functional_session, db_user)
        episode = await _create_episode(functional_session, db_user, podcast)
        episode_id = episode.id

        response = client.patch(f"/api/episodes/{episode_id}/", json={})

        assert response.status_code == 400, response.text
        functional_session.expire_all()
        persisted = await functional_session.get(Episode, episode_id)
        assert persisted is not None and persisted.title == "Functional episode"

    async def test_delete__finished_episode_with_unused_media__removes_records(
        self,
        episode_api_client: tuple[
            TestClient[PodcastApp], FakeTaskQueue, FakeStorage, FakeMediaSource
        ],
        db_user: User,
        functional_session: AsyncSession,
    ) -> None:
        client, _, _, _ = episode_api_client
        podcast = await _create_podcast(functional_session, db_user)
        audio = File(
            type=MediaType.AUDIO,
            path="audio/delete.mp3",
            size=128,
            owner_id=db_user.id,
            access_token=File.generate_token(),
        )
        functional_session.add(audio)
        await functional_session.commit()
        audio_id = audio.id
        episode = await _create_episode(functional_session, db_user, podcast)
        episode.audio_id = audio.id
        await functional_session.commit()
        episode_id = episode.id

        response = client.delete(f"/api/episodes/{episode_id}/")

        assert response.status_code == 204, response.text
        functional_session.expire_all()
        assert await functional_session.get(Episode, episode_id) is None
        assert await functional_session.get(File, audio_id) is None

    async def test_update_download_and_delete__ownership_and_transitions__persisted(
        self,
        episode_api_client: tuple[
            TestClient[PodcastApp], FakeTaskQueue, FakeStorage, FakeMediaSource
        ],
        db_user: User,
        functional_session: AsyncSession,
    ) -> None:
        client, queue, _, _ = episode_api_client
        podcast = await _create_podcast(functional_session, db_user)
        episode = await _create_episode(functional_session, db_user, podcast)
        foreign_user = User(email="other@podcast.dev", password="hashed", is_active=True)
        functional_session.add(foreign_user)
        await functional_session.commit()
        foreign_podcast = await _create_podcast(functional_session, foreign_user)
        foreign_episode = await _create_episode(functional_session, foreign_user, foreign_podcast)

        denied = client.patch(f"/api/episodes/{foreign_episode.id}/", json={"title": "Stolen"})
        updated = client.patch(f"/api/episodes/{episode.id}/", json={"title": "Updated"})
        downloaded = client.put(f"/api/episodes/{episode.id}/download/")
        conflict = client.put(f"/api/episodes/{episode.id}/download/")

        assert_error_response(
            denied,
            status_code=404,
            code="NOT_FOUND",
            details=f"Episode with id {foreign_episode.id} not found",
        )
        assert updated.status_code == 200, updated.text
        assert downloaded.status_code == 200, downloaded.text
        assert_error_response(
            conflict,
            status_code=409,
            code="CONFLICT",
            details="Episode is already in progress",
        )
        episode_id = episode.id
        functional_session.expire_all()
        persisted = await functional_session.get(Episode, episode_id)
        assert persisted is not None and persisted.title == "Updated"
        assert persisted.status == EpisodeStatus.DOWNLOADING
        assert queue.enqueued[-1].task.__class__.__name__ == "UploadedEpisodeTask"
        cannot_delete = client.delete(f"/api/episodes/{episode_id}/")
        assert_error_response(
            cannot_delete,
            status_code=409,
            code="CONFLICT",
            details="Episode in progress cannot be deleted",
        )


class TestEpisodeCancellationAPI:
    async def test_cancel_downloading__downloading_episode__persists_and_records_effects(
        self,
        episode_api_client: tuple[
            TestClient[PodcastApp], FakeTaskQueue, FakeStorage, FakeMediaSource
        ],
        db_user: User,
        functional_session: AsyncSession,
        mocked_redis: FakeRedis,
    ) -> None:
        client, queue, _, _ = episode_api_client
        podcast = await _create_podcast(functional_session, db_user)
        episode = await _create_episode(
            functional_session, db_user, podcast, status=EpisodeStatus.DOWNLOADING
        )
        episode_id = episode.id

        response = client.put(f"/api/episodes/{episode_id}/cancel-downloading/")

        assert response.status_code == 200, response.text
        assert [task.__name__ for task, _, _ in queue.cancelled] == [
            "DownloadEpisodeTask",
            "DownloadEpisodeImageTask",
        ]
        settings = get_redis_settings()
        published = dict(mocked_redis.published)
        notice = ProgressStatusChanged.model_validate_json(
            published[owner_progress_channel(settings, db_user.id)]
        )
        assert notice.owner_id == db_user.id and notice.episode_ids == [episode_id]
        assert published[settings.progress_pubsub_ch] == settings.progress_pubsub_signal
        assert settings.stop_downloading_pubsub_ch in published
        functional_session.expire_all()
        persisted = await functional_session.get(Episode, episode_id)
        assert persisted is not None and persisted.status == EpisodeStatus.CANCELING

    async def test_cancel_downloading__non_downloading_episode__fails_without_effects(
        self,
        episode_api_client: tuple[
            TestClient[PodcastApp], FakeTaskQueue, FakeStorage, FakeMediaSource
        ],
        db_user: User,
        functional_session: AsyncSession,
        mocked_redis: FakeRedis,
    ) -> None:
        client, queue, _, _ = episode_api_client
        podcast = await _create_podcast(functional_session, db_user)
        episode = await _create_episode(functional_session, db_user, podcast)

        response = client.put(f"/api/episodes/{episode.id}/cancel-downloading/")

        assert response.status_code == 409, response.text
        assert queue.cancelled == []
        assert mocked_redis.published == []


class TestCookieLifecycleAPI:
    async def test_get_list__multiple_cookies_per_source__returns_latest_per_source(
        self,
        episode_api_client: tuple[
            TestClient[PodcastApp], FakeTaskQueue, FakeStorage, FakeMediaSource
        ],
        db_user: User,
        functional_session: AsyncSession,
    ) -> None:
        client, _, _, _ = episode_api_client
        first = Cookie(source_type=SourceType.YOUTUBE, data="first", owner_id=db_user.id)
        functional_session.add(first)
        await functional_session.commit()
        latest = Cookie(source_type=SourceType.YOUTUBE, data="latest", owner_id=db_user.id)
        yandex = Cookie(source_type=SourceType.YANDEX, data="yandex", owner_id=db_user.id)
        functional_session.add_all((latest, yandex))
        await functional_session.commit()

        response = client.get("/api/cookies/")

        assert response.status_code == 200, response.text
        items = response.json()
        assert {item["id"] for item in items} == {latest.id, yandex.id}
        assert first.id not in {item["id"] for item in items}

    @pytest.mark.parametrize(
        "data, files, message, details",
        [
            (
                {},
                {},
                "Requested data is not valid.",
                {"source_type": "Source type is required."},
            ),
            (
                {"source_type": "unsupported"},
                {"file": ("cookie.txt", b"x", "text/plain")},
                "Requested data is not valid.",
                {"source_type": "Unsupported source type."},
            ),
            (
                {"source_type": "youtube"},
                {},
                "Requested data is not valid.",
                "Invalid multipart/form-data",
            ),
        ],
    )
    async def test_create__invalid_multipart__does_not_persist(
        self,
        episode_api_client: tuple[
            TestClient[PodcastApp], FakeTaskQueue, FakeStorage, FakeMediaSource
        ],
        functional_session: AsyncSession,
        data: dict[str, str],
        files: dict[str, tuple[str, bytes, str]],
        message: str,
        details: str | dict[str, str],
    ) -> None:
        client, _, _, _ = episode_api_client

        response = client.post("/api/cookies/", data=data, files=files)

        assert_error_response(
            response,
            status_code=400,
            code="INVALID_PARAMETERS",
            message=message,
            details=details,
        )
        assert not list((await functional_session.scalars(select(Cookie))).all())

    async def test_create_list_update_and_delete__owned_cookie__persists(
        self,
        episode_api_client: tuple[
            TestClient[PodcastApp], FakeTaskQueue, FakeStorage, FakeMediaSource
        ],
        functional_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(Cookie, "get_encrypted_data", lambda value: f"encrypted:{value}")
        client, _, _, _ = episode_api_client

        created = client.post(
            "/api/cookies/",
            data={"source_type": "youtube"},
            files={"file": ("cookies.txt", b"first", "text/plain")},
        )
        assert created.status_code == 201, created.text
        cookie_id = created.json()["id"]
        listed = client.get("/api/cookies/")
        updated = client.put(
            f"/api/cookies/{cookie_id}/",
            data={"source_type": "yandex"},
            files={"file": ("cookies.txt", b"second", "text/plain")},
        )

        assert listed.status_code == 200, listed.text
        assert [cookie["id"] for cookie in listed.json()] == [cookie_id]
        assert updated.status_code == 200, updated.text
        functional_session.expire_all()
        persisted = await functional_session.get(Cookie, cookie_id)
        assert persisted is not None
        assert persisted.source_type is SourceType.YANDEX
        assert persisted.data == "encrypted:second"
        deleted = client.delete(f"/api/cookies/{cookie_id}/")
        assert deleted.status_code == 204, deleted.text
        functional_session.expire_all()
        assert await functional_session.get(Cookie, cookie_id) is None

    async def test_delete_and_get__linked_or_foreign_cookie__fail(
        self,
        episode_api_client: tuple[
            TestClient[PodcastApp], FakeTaskQueue, FakeStorage, FakeMediaSource
        ],
        db_user: User,
        functional_session: AsyncSession,
    ) -> None:
        client, _, _, _ = episode_api_client
        cookie = Cookie(source_type=SourceType.YOUTUBE, data="encrypted", owner_id=db_user.id)
        functional_session.add(cookie)
        await functional_session.commit()
        await functional_session.refresh(cookie)
        podcast = await _create_podcast(functional_session, db_user)
        await _create_episode(functional_session, db_user, podcast, cookie_id=cookie.id)
        other = User(email="foreign@podcast.dev", password="hashed", is_active=True)
        functional_session.add(other)
        await functional_session.commit()
        foreign_cookie = Cookie(source_type=SourceType.YANDEX, data="encrypted", owner_id=other.id)
        functional_session.add(foreign_cookie)
        await functional_session.commit()
        await functional_session.refresh(foreign_cookie)

        linked = client.delete(f"/api/cookies/{cookie.id}/")
        foreign = client.get(f"/api/cookies/{foreign_cookie.id}/")

        assert_error_response(
            linked,
            status_code=409,
            code="CONFLICT",
            details="There are episodes related to this cookie.",
        )
        assert_error_response(
            foreign,
            status_code=404,
            code="NOT_FOUND",
            details=f"Cookie with id {foreign_cookie.id} not found",
        )


class TestProfileCookieManagement:
    async def test_upload_without_encryption_key_shows_error_without_saving(
        self,
        profile_client: TestClient[PodcastApp],
        functional_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings = _make_settings(api_debug_mode=True).model_copy(
            update={"sens_data_encrypt_key": None}
        )
        monkeypatch.setattr("src.modules.services.encryption.get_app_settings", lambda: settings)
        response = profile_client.post(
            "/profile/cookies/",
            headers={"X-Requested-With": "XMLHttpRequest", "Sec-Fetch-Site": "same-origin"},
            data={"source_type": "YANDEX"},
            files={"file": ("cookies.txt", b"fake-cookie-data", "text/plain")},
        )

        assert response.status_code == 200
        assert "Cookie storage is not configured" in response.text
        assert 'value="YANDEX" selected' in response.text
        assert "fake-cookie-data" not in response.text
        assert not list((await functional_session.scalars(select(Cookie))).all())

    async def test_upload_with_encryption_key_stores_encrypted_content(
        self,
        profile_client: TestClient[PodcastApp],
        functional_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings = _make_settings(api_debug_mode=True).model_copy(
            update={"sens_data_encrypt_key": "test-key-only-" * 4}
        )
        monkeypatch.setattr("src.modules.services.encryption.get_app_settings", lambda: settings)
        response = profile_client.post(
            "/profile/cookies/",
            headers={"X-Requested-With": "XMLHttpRequest", "Sec-Fetch-Site": "same-origin"},
            data={"source_type": "YOUTUBE"},
            files={"file": ("cookies.txt", b"fake-cookie-data", "text/plain")},
        )

        assert response.status_code == 200 and "Cookie file saved" in response.text
        cookie = await functional_session.scalar(select(Cookie))
        assert cookie is not None and cookie.data != "fake-cookie-data"
        assert SensitiveData().decrypt(cookie.data) == "fake-cookie-data"

    async def test_cookie_selection_uses_latest_owned_source(
        self, functional_session: AsyncSession, db_user: User, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        other = User(email="selection-other@podcast.dev", password="hashed", is_active=True)
        functional_session.add(other)
        await functional_session.flush()
        old = Cookie(source_type=SourceType.YOUTUBE, data="old", owner_id=db_user.id)
        functional_session.add(old)
        await functional_session.flush()
        latest = Cookie(source_type=SourceType.YOUTUBE, data="new", owner_id=db_user.id)
        foreign = Cookie(source_type=SourceType.YOUTUBE, data="foreign", owner_id=other.id)
        functional_session.add_all((latest, foreign))
        await functional_session.commit()
        monkeypatch.setattr(Cookie, "as_file", AsyncMock(return_value=Path("/tmp/test-cookie")))
        monkeypatch.setattr("src.modules.db.utils.processing_utils.delete_file", Mock())

        async with cookie_file_ctx(functional_session, db_user.id, SourceType.YOUTUBE) as cookie:
            assert cookie is not None and cookie.id == latest.id

    async def test_upload_replace_and_delete_are_scoped_to_user(
        self,
        profile_client: TestClient[PodcastApp],
        db_user: User,
        functional_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(Cookie, "get_encrypted_data", lambda value: f"encrypted:{value}")
        other = User(email="profile-other@podcast.dev", password="hashed", is_active=True)
        functional_session.add(other)
        await functional_session.flush()
        foreign = Cookie(source_type=SourceType.YOUTUBE, data="foreign-secret", owner_id=other.id)
        functional_session.add(foreign)
        await functional_session.commit()
        user_id, other_id = db_user.id, other.id
        headers = {"X-Requested-With": "XMLHttpRequest", "Sec-Fetch-Site": "same-origin"}

        created = profile_client.post(
            "/profile/cookies/",
            headers=headers,
            data={"source_type": "YOUTUBE"},
            files={"file": ("cookies.txt", b"first", "text/plain")},
        )
        assert created.status_code == 200, created.text
        assert "Cookie file saved." in created.text
        assert 'hx-post="/profile/cookies/YOUTUBE/delete/"' in created.text
        assert 'aria-label="Replace YouTube cookies"' in created.text
        assert 'hx-swap-oob="true"' in created.text
        assert "encrypted:first" not in created.text
        assert "foreign-secret" not in created.text
        replaced = profile_client.post(
            "/profile/cookies/",
            headers=headers,
            data={"source_type": "YOUTUBE"},
            files={"file": ("cookies.txt", b"second", "text/plain")},
        )
        assert replaced.status_code == 200, replaced.text
        functional_session.expire_all()
        own = list(
            (
                await functional_session.scalars(select(Cookie).where(Cookie.owner_id == user_id))
            ).all()
        )
        assert len(own) == 1 and own[0].data == "encrypted:second"

        await functional_session.refresh(db_user)
        deleted = profile_client.post("/profile/cookies/YOUTUBE/delete/", headers=headers)
        assert deleted.status_code == 200, deleted.text
        assert 'aria-label="Replace YouTube cookies"' not in deleted.text
        functional_session.expire_all()
        remaining = list((await functional_session.scalars(select(Cookie))).all())
        assert len(remaining) == 1 and remaining[0].owner_id == other_id

    async def test_upload_rejects_cross_origin_request(
        self, profile_client: TestClient[PodcastApp]
    ) -> None:
        response = profile_client.post(
            "/profile/cookies/",
            headers={"X-Requested-With": "XMLHttpRequest", "Sec-Fetch-Site": "cross-site"},
            data={"source_type": "YOUTUBE"},
            files={"file": ("cookies.txt", b"secret", "text/plain")},
        )
        assert response.status_code == 403

    async def test_delete_explains_linked_episode_restriction(
        self,
        profile_client: TestClient[PodcastApp],
        db_user: User,
        functional_session: AsyncSession,
    ) -> None:
        cookie = Cookie(source_type=SourceType.YOUTUBE, data="encrypted", owner_id=db_user.id)
        functional_session.add(cookie)
        await functional_session.commit()
        podcast = await _create_podcast(functional_session, db_user)
        await _create_episode(functional_session, db_user, podcast, cookie_id=cookie.id)

        response = profile_client.post(
            "/profile/cookies/YOUTUBE/delete/",
            headers={"X-Requested-With": "XMLHttpRequest", "Sec-Fetch-Site": "same-origin"},
        )

        assert response.status_code == 200
        assert "Remove those episodes first" in response.text
        assert await functional_session.get(Cookie, cookie.id) is not None


class TestProfilePageManagement:
    async def test_editors_and_cookie_list_show_only_uploaded_sources(
        self, profile_client: TestClient[PodcastApp]
    ) -> None:
        cookies = profile_client.get("/profile/cookies/")
        assert cookies.status_code == 200
        assert "YouTube" not in cookies.text and "Yandex" not in cookies.text
        cookie_editor = profile_client.get("/profile/editor/?view=cookie&source=YANDEX")
        assert cookie_editor.status_code == 200
        assert 'id="cookie-file"' in cookie_editor.text
        assert 'value="YANDEX" selected' in cookie_editor.text
        token_editor = profile_client.get("/profile/editor/?view=token")
        assert token_editor.status_code == 200 and 'id="token-name"' in token_editor.text

    async def test_ip_history_lazy_loads_without_skipping_after_deletion(
        self,
        profile_client: TestClient[PodcastApp],
        db_user: User,
        functional_session: AsyncSession,
    ) -> None:
        created_at = datetime(2027, 1, 1, 12, 30, tzinfo=UTC)
        entries = [
            UserIP(hashed_address=f"ip-{index:02d}", user_id=db_user.id, created_at=created_at)
            for index in range(21)
        ]
        functional_session.add_all(entries)
        await functional_session.commit()
        first = profile_client.get("/profile/ips/")
        assert first.status_code == 200
        assert "ip-20" in first.text and "ip-10" not in first.text
        assert created_at.strftime("%b %d, %Y, %H:%M") in first.text
        assert 'hx-trigger="intersect once root:main"' in first.text
        cursor = re.search(r'hx-get="(/profile/ips/more/\?[^"]+)"', first.text)
        assert cursor is not None
        headers = {"X-Requested-With": "XMLHttpRequest", "Sec-Fetch-Site": "same-origin"}
        deleted = profile_client.post(f"/profile/ips/{entries[-1].id}/delete/", headers=headers)
        assert deleted.status_code == 200
        second = profile_client.get(unescape(cursor.group(1)))
        assert second.status_code == 200
        assert "ip-10" in second.text and "ip-01" in second.text and "ip-00" not in second.text
        cursor = re.search(r'hx-get="(/profile/ips/more/\?[^"]+)"', second.text)
        assert cursor is not None
        last = profile_client.get(unescape(cursor.group(1)))
        assert last.status_code == 200 and "ip-00" in last.text
        assert 'id="profile-ip-more"' not in last.text

    async def test_created_token_authenticates_until_revoked(
        self, profile_client: TestClient[PodcastApp], functional_session: AsyncSession
    ) -> None:
        headers = {"X-Requested-With": "XMLHttpRequest", "Sec-Fetch-Site": "same-origin"}
        created = profile_client.post(
            "/profile/tokens/", headers=headers, data={"name": "Client", "expires_in_days": "7"}
        )
        assert created.status_code == 200
        match = re.search(r"<code[^>]*>([^<]+)</code>", created.text)
        assert match is not None
        raw_token = match.group(1)
        authenticated = profile_client.get(
            "/api/auth/me/", headers={"Authorization": f"Bearer {raw_token}"}
        )
        assert authenticated.status_code == 200
        token = await functional_session.scalar(select(UserAccessToken))
        assert token is not None and token.token != raw_token
        token.enabled = False
        await functional_session.commit()
        disabled = profile_client.get(
            "/api/auth/me/", headers={"Authorization": f"Bearer {raw_token}"}
        )
        assert disabled.status_code == 401
        token.enabled = True
        token.expires_in = utcnow() - timedelta(days=1)
        await functional_session.commit()
        expired = profile_client.get(
            "/api/auth/me/", headers={"Authorization": f"Bearer {raw_token}"}
        )
        assert expired.status_code == 401
        assert (
            profile_client.post(f"/profile/tokens/{token.id}/delete/", headers=headers).status_code
            == 200
        )
        revoked = profile_client.get(
            "/api/auth/me/", headers={"Authorization": f"Bearer {raw_token}"}
        )
        assert revoked.status_code == 401

    async def test_edit_requires_current_password_and_updates_user(
        self,
        profile_client: TestClient[PodcastApp],
        db_user: User,
        functional_session: AsyncSession,
    ) -> None:
        db_user.password = User.make_password("old-test-password")
        await functional_session.commit()
        user_id = db_user.id
        headers = {"X-Requested-With": "XMLHttpRequest", "Sec-Fetch-Site": "same-origin"}
        payload = {
            "email": "updated@podcast.dev",
            "current_password": "wrong",
            "password_1": "new-test-password",
            "password_2": "new-test-password",
        }
        rejected = profile_client.post("/profile/edit/", data=payload, headers=headers)
        assert rejected.status_code == 200 and "Current password is incorrect" in rejected.text
        functional_session.expire_all()
        await functional_session.refresh(db_user)
        assert db_user.email == "functional-user@podcast.dev"
        payload["current_password"] = "old-test-password"
        accepted = profile_client.post("/profile/edit/", data=payload, headers=headers)
        assert accepted.status_code == 200 and "Profile updated" in accepted.text
        functional_session.expire_all()
        persisted = await functional_session.get(User, user_id)
        assert persisted is not None and persisted.email == "updated@podcast.dev"
        assert persisted.verify_password("new-test-password")

    async def test_edit_rejects_mismatched_passwords_and_cross_origin(
        self, profile_client: TestClient[PodcastApp]
    ) -> None:
        payload = {
            "email": "updated@podcast.dev",
            "current_password": "test-password",
            "password_1": "first-password",
            "password_2": "different-password",
        }
        mismatched = profile_client.post(
            "/profile/edit/",
            data=payload,
            headers={"X-Requested-With": "XMLHttpRequest", "Sec-Fetch-Site": "same-origin"},
        )
        assert mismatched.status_code == 200 and "matching new passwords" in mismatched.text
        cross_origin = profile_client.post(
            "/profile/edit/",
            data=payload,
            headers={"X-Requested-With": "XMLHttpRequest", "Sec-Fetch-Site": "cross-site"},
        )
        assert cross_origin.status_code == 403

    async def test_tokens_and_ip_history_are_scoped_to_the_current_user(
        self,
        profile_client: TestClient[PodcastApp],
        db_user: User,
        functional_session: AsyncSession,
    ) -> None:
        other = User(email="profile-foreign@podcast.dev", password="hashed", is_active=True)
        functional_session.add(other)
        await functional_session.flush()
        foreign_token = UserAccessToken(
            name="foreign token",
            token="foreign-hash",
            user_id=other.id,
            expires_in=utcnow() + timedelta(days=1),
        )
        foreign_ip = UserIP(hashed_address="foreign-ip-hash", user_id=other.id)
        own_ip = UserIP(hashed_address="own-ip-hash", user_id=db_user.id)
        functional_session.add_all((foreign_token, foreign_ip, own_ip))
        await functional_session.commit()
        foreign_token_id, foreign_ip_id = foreign_token.id, foreign_ip.id
        headers = {"X-Requested-With": "XMLHttpRequest", "Sec-Fetch-Site": "same-origin"}
        created = profile_client.post(
            "/profile/tokens/", headers=headers, data={"name": "Personal", "expires_in_days": "7"}
        )
        assert created.status_code == 200 and "Copy this token now" in created.text
        listed = profile_client.get("/profile/tokens/")
        assert listed.status_code == 200 and "Personal" in listed.text
        assert "foreign token" not in listed.text and "foreign-hash" not in listed.text
        ips = profile_client.get("/profile/ips/")
        assert "own-ip-hash" in ips.text and "foreign-ip-hash" not in ips.text
        assert (
            profile_client.post(
                f"/profile/tokens/{foreign_token_id}/delete/", headers=headers
            ).status_code
            == 200
        )
        assert (
            profile_client.post(
                f"/profile/ips/{foreign_ip_id}/delete/", headers=headers
            ).status_code
            == 200
        )
        functional_session.expire_all()
        assert await functional_session.get(UserAccessToken, foreign_token_id) is not None
        assert await functional_session.get(UserIP, foreign_ip_id) is not None


class TestMediaUploadAPI:
    async def test_upload_audio_and_image__valid_files__use_external_fakes(
        self,
        episode_api_client: tuple[
            TestClient[PodcastApp], FakeTaskQueue, FakeStorage, FakeMediaSource
        ],
    ) -> None:
        client, _, storage, _ = episode_api_client

        audio = client.post(
            "/api/media/upload/audio/",
            files={"file": ("episode.mp3", b"audio-content", "audio/mpeg")},
        )
        image = client.post(
            "/api/media/upload/image/",
            files={"file": ("cover.jpg", b"image-content", "image/jpeg")},
        )

        assert audio.status_code == 201, audio.text
        assert image.status_code == 201, image.text
        assert audio.json()["size"] == len(b"audio-content")
        assert image.json()["preview_url"].startswith("fake-storage://")
        assert len(storage.uploads) == 2

    async def test_upload_image__storage_failure__returns_error_without_persistence(
        self,
        db_user: User,
        mocked_app_lifecycle: FakeLifecycle,
        mocked_rq_queue: FakeTaskQueue,
        mocked_storage: FakeStorage,
        mocked_media_processor: FakeMediaProcessor,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        mocked_storage.return_none = True
        mocked_media_processor.metadata = AudioMetadata(duration=1)

        async def authenticate_as_db_user(_: object, __: object) -> AuthenticationResult:
            return AuthenticationResult(user=db_user, auth=None)

        monkeypatch.setattr(
            "src.modules.auth.middlewares.APIAuthMiddleware.authenticate_request",
            authenticate_as_db_user,
        )
        with TestClient(
            app=make_app(settings=_make_settings(api_debug_mode=True)),
            raise_server_exceptions=False,
        ) as client:
            response = client.post(
                "/api/media/upload/image/",
                files={"file": ("cover.jpg", b"image-content", "image/jpeg")},
            )

        assert_error_response(
            response,
            status_code=400,
            code="INVALID_PARAMETERS",
            details={"file": "Could not upload image file."},
        )

    @pytest.mark.parametrize(
        ("path", "files", "details"),
        [
            ("/api/media/upload/audio/", {}, {"file": "File is required."}),
            ("/api/media/upload/image/", {}, {"file": "File is required."}),
            (
                "/api/media/upload/audio/",
                {"file": ("cover.jpg", b"image", "image/jpeg")},
                {"file": "File must be audio."},
            ),
            (
                "/api/media/upload/image/",
                {"file": ("episode.mp3", b"audio", "audio/mpeg")},
                {"file": "File must be image."},
            ),
        ],
    )
    async def test_upload__missing_or_wrong_content_type__fails(
        self,
        episode_api_client: tuple[
            TestClient[PodcastApp], FakeTaskQueue, FakeStorage, FakeMediaSource
        ],
        path: str,
        files: dict[str, tuple[str, bytes, str]],
        details: dict[str, str],
    ) -> None:
        client, _, storage, _ = episode_api_client

        response = client.post(path, files=files)

        assert_error_response(
            response,
            status_code=400,
            code="INVALID_PARAMETERS",
            details=details,
        )
        assert storage.uploads == []
