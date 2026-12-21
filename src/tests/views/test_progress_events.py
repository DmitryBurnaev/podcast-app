from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
import json
from typing import cast
from unittest.mock import AsyncMock, MagicMock, create_autospec

import pytest
from jinja2 import Template
from litestar import Request
from litestar.response.sse import ServerSentEventMessage
from litestar.testing import TestClient
from redis.asyncio.client import PubSub

from src.main import PodcastApp
from src.modules.common.types import AppRequest, OwnerScope
from src.modules.schemas.progress import StreamEpisode, StreamProgress
from src.modules.services.progress import ProgressOperations
from src.modules.services.progress_events import ProgressStatusChanged, owner_progress_channel
from src.modules.services.redis import RedisClient
from src.modules.services.task_notifications import new_notification
from src.modules.views import progress as progress_view
from src.settings.app import AppSettings

SCOPE = OwnerScope(17)


@dataclass
class StreamClock:
    arrivals: list[tuple[float, dict[str, str]]] = field(default_factory=list)
    now: float = 0

    async def get_message(self, timeout: float) -> dict[str, str] | None:
        until = self.now + timeout
        if self.arrivals and self.arrivals[0][0] <= until:
            arrived_at, message = self.arrivals.pop(0)
            self.now = max(self.now, arrived_at)
            return message

        self.now = until
        return None


def _notice(owner_id: int = 17, episode_id: int = 2) -> dict[str, str]:
    return {
        "data": ProgressStatusChanged(owner_id=owner_id, episode_ids=[episode_id]).model_dump_json()
    }


def _stream(
    monkeypatch: pytest.MonkeyPatch,
    settings: AppSettings,
    clock: StreamClock,
    snapshots: list[list[StreamEpisode]],
    episode_id: int | None = None,
) -> tuple[AsyncGenerator[ServerSentEventMessage, None], MagicMock, MagicMock]:
    operations = create_autospec(ProgressOperations, instance=True, spec_set=True)
    operations.stream_snapshot.side_effect = snapshots

    def read_progress(episodes: list[StreamEpisode]) -> dict[int, StreamProgress]:
        return {
            episode.id: StreamProgress(episode.status, min(100, clock.now * 10), 100)
            for episode in episodes
        }

    operations.stream_progress.side_effect = read_progress
    pubsub = create_autospec(PubSub, instance=True, spec_set=True)
    pubsub.get_message.side_effect = clock.get_message
    redis = create_autospec(RedisClient, instance=True, spec_set=True)
    redis.async_pubsub.return_value = pubsub
    template = Template("{{ episode.status }} {{ progress.completed|int }}%")
    request = MagicMock(spec=Request)
    request.app.template_engine.get_template.return_value = template
    monkeypatch.setattr(progress_view, "RedisClient", lambda: redis)
    monkeypatch.setattr(progress_view, "ProgressOperations", lambda: operations)
    monkeypatch.setattr(progress_view, "owner_notifications", AsyncMock(return_value=[]))
    monkeypatch.setattr(progress_view, "monotonic", lambda: clock.now)
    return (
        progress_view.progress_events(cast(AppRequest, request), SCOPE, settings, episode_id),
        operations,
        pubsub,
    )


class TestProgressEvents:
    async def test_task_snapshot_and_live_events_are_scoped_to_owner(
        self, monkeypatch: pytest.MonkeyPatch, app_settings: AppSettings
    ) -> None:
        own = new_notification(17, "cover", 2, "job")
        foreign = new_notification(18, "cover", 3, "other")
        clock = StreamClock(
            [
                (
                    1,
                    {
                        "data": json.dumps(
                            {"type": "task_notification", "notification": foreign.model_dump()}
                        )
                    },
                ),
                (
                    2,
                    {
                        "data": json.dumps(
                            {"type": "task_notification", "notification": own.model_dump()}
                        )
                    },
                ),
            ]
        )
        events, _, _ = _stream(monkeypatch, app_settings, clock, [[]])
        monkeypatch.setattr(progress_view, "owner_notifications", AsyncMock(return_value=[own]))

        snapshot = await anext(events)
        live = await anext(events)
        await events.aclose()

        assert snapshot.event == "task-snapshot"
        assert json.loads(snapshot.data)["id"] == own.id
        assert live.event == "task"
        assert json.loads(live.data)["owner_id"] == 17

    @pytest.mark.parametrize("path", ["/episodes/progress/events/", "/episodes/more/"])
    def test_browser_routes_require_session(
        self, auth_required_client: TestClient[PodcastApp], path: str
    ) -> None:
        response = auth_required_client.get(path, follow_redirects=False)
        assert response.status_code == 302
        assert response.headers["location"] == "/login"

    async def test_reconnected_stream_includes_owned_episode_already_finished(
        self, monkeypatch: pytest.MonkeyPatch, app_settings: AppSettings
    ) -> None:
        events, operations, pubsub = _stream(
            monkeypatch, app_settings, StreamClock(), [[StreamEpisode(2, "PUBLISHED", None)]], 2
        )

        assert (await anext(events)).data == "PUBLISHED 0%"
        await events.aclose()

        operations.stream_snapshot.assert_awaited_once_with(SCOPE, {2}, include_active=True)
        pubsub.aclose.assert_awaited_once()

    async def test_idle_heartbeats_do_not_read_sql_or_redis_progress(
        self, monkeypatch: pytest.MonkeyPatch, app_settings: AppSettings
    ) -> None:
        clock = StreamClock(
            [(2, _notice(owner_id=18)), (4, {"data": app_settings.redis.progress_pubsub_signal})]
        )
        events, operations, pubsub = _stream(monkeypatch, app_settings, clock, [[]])
        for seconds in range(15, 60 + 1, 15):
            assert (await anext(events)).comment == "keepalive"
            assert clock.now == seconds

        await events.aclose()

        operations.stream_snapshot.assert_awaited_once_with(SCOPE, set(), include_active=True)
        operations.stream_progress.assert_not_awaited()
        pubsub.subscribe.assert_awaited_once_with(owner_progress_channel(app_settings.redis, 17))
        pubsub.aclose.assert_awaited_once()

    @pytest.mark.parametrize("final_status", ["PUBLISHED", "ERROR", "NEW"])
    async def test_status_notices_start_progress_and_emit_terminal_state(
        self, monkeypatch: pytest.MonkeyPatch, app_settings: AppSettings, final_status: str
    ) -> None:
        clock = StreamClock([(2, _notice()), (4, _notice())])
        events, operations, _ = _stream(
            monkeypatch,
            app_settings,
            clock,
            [
                [],
                [StreamEpisode(2, "DOWNLOADING", "download")],
                [StreamEpisode(2, final_status, None)],
            ],
        )

        assert (await anext(events)).data == "DOWNLOADING 20%"
        assert (await anext(events)).data == "DOWNLOADING 30%"
        assert (await anext(events)).data == f"{final_status} 40%"
        assert (await anext(events)).comment == "keepalive"
        await events.aclose()

        assert operations.stream_snapshot.await_args_list == [
            ((SCOPE, set()), {"include_active": True}),
            ((SCOPE, {2}), {"include_active": False}),
            ((SCOPE, {2}), {"include_active": False}),
        ]
        assert operations.stream_progress.await_count == 3

    async def test_active_stream_reconciles_a_lost_terminal_notice_after_thirty_seconds(
        self, monkeypatch: pytest.MonkeyPatch, app_settings: AppSettings
    ) -> None:
        clock = StreamClock()
        events, operations, _ = _stream(
            monkeypatch,
            app_settings,
            clock,
            [[StreamEpisode(2, "DOWNLOADING", "download")], [StreamEpisode(2, "PUBLISHED", None)]],
        )

        assert (await anext(events)).data == "DOWNLOADING 0%"
        while clock.now < 30:
            message = await anext(events)

        assert clock.now == 30
        assert message.data == "PUBLISHED 100%"
        assert operations.stream_snapshot.await_args_list == [
            ((SCOPE, set()), {"include_active": True}),
            ((SCOPE, {2}), {"include_active": True}),
        ]
        await events.aclose()

    async def test_stream_lifetime_forces_a_fresh_connection(
        self, monkeypatch: pytest.MonkeyPatch, app_settings: AppSettings
    ) -> None:
        clock = StreamClock()
        events, operations, pubsub = _stream(monkeypatch, app_settings, clock, [[]])
        comments = [message.comment async for message in events]

        assert comments == ["keepalive"] * 19
        assert clock.now == 300
        operations.stream_snapshot.assert_awaited_once()
        pubsub.aclose.assert_awaited_once()
