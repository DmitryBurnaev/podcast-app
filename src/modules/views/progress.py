from collections.abc import AsyncGenerator
import json
import logging
from time import monotonic
from typing import Literal

from litestar import get
from litestar.di import NamedDependency
from litestar.params import FromQuery
from litestar.response import ServerSentEvent
from litestar.response.sse import ServerSentEventMessage
from pydantic import ValidationError

from src.modules.common.constants import get_episode_status_label
from src.modules.common.types import AppRequest, OwnerScope
from src.modules.schemas.progress import StreamEpisode, StreamProgress
from src.modules.services.progress import ProgressOperations
from src.modules.services.progress_events import ProgressStatusChanged, owner_progress_channel
from src.modules.services.redis import RedisClient
from src.modules.services.task_notifications import TaskNotification, owner_notifications
from src.modules.views.base import BaseViewController
from src.settings.app import AppSettings

HEARTBEAT_SECONDS = 15.0
RECONCILE_SECONDS = 30.0
PROGRESS_INTERVAL = 1.0
STREAM_LIFETIME = 300.0
logger = logging.getLogger(__name__)


def _notification_event(
    message: dict | None, owner_id: int
) -> TaskNotification | Literal["history-changed"] | None:
    data = message.get("data") if message else None
    if not isinstance(data, (str, bytes)):
        return None
    try:
        payload = json.loads(data)
        if not isinstance(payload, dict):
            return None

        if payload.get("type") == "history_changed" and payload.get("owner_id") == owner_id:
            return "history-changed"

        if payload.get("type") != "task_notification":
            return None
        notification = TaskNotification.model_validate(payload.get("notification"))
    except ValueError, ValidationError:
        return None
    return notification if notification.owner_id == owner_id else None


def _changed_ids(message: dict | None, owner_id: int) -> set[int]:
    data = message.get("data") if message else None
    if not isinstance(data, (str, bytes)):
        return set()

    try:
        event = ProgressStatusChanged.model_validate_json(data)
    except ValidationError:
        return set()

    return set(event.episode_ids) if event.owner_id == owner_id else set()


async def progress_events(
    request: AppRequest,
    user_scope: OwnerScope,
    settings: AppSettings,
    episode_id: int | None = None,
) -> AsyncGenerator[ServerSentEventMessage, None]:
    """Stream current progress without consulting PostgreSQL on idle keepalives."""
    engine = request.app.template_engine
    if engine is None:
        raise RuntimeError("Template engine is not configured")

    template = engine.get_template("snippets/episode_status.html")
    operations = ProgressOperations()
    pubsub = RedisClient().async_pubsub(ignore_subscribe_messages=True)
    latest: dict[int, tuple[str, StreamProgress]] = {}

    async def render_updates(episodes: dict[int, StreamEpisode]) -> str:
        progress = await operations.stream_progress(episodes.values())
        fragments = []
        for current_id, episode in episodes.items():
            state = (episode.status, progress[current_id])
            if latest.get(current_id) == state:
                continue
            if episode.download_key is None:
                latest.pop(current_id, None)
            else:
                latest[current_id] = state
            fragments.append(
                template.render(
                    episode=episode,
                    progress=state[1],
                    oob=True,
                    get_episode_status_label=get_episode_status_label,
                )
            )

        return "".join(fragments)

    try:
        await pubsub.subscribe(owner_progress_channel(settings.redis, user_scope.user_id))
        try:
            notifications = await owner_notifications(user_scope.user_id)
        except Exception as exc:
            logger.exception("Unable to restore background task notifications: %r", exc)
            notifications = []

        for saved_notification in notifications:
            yield ServerSentEventMessage(
                event="task-snapshot", data=saved_notification.model_dump_json()
            )

        latest_tasks = {item.id: item.status for item in notifications}
        initial_ids = {episode_id} if episode_id is not None else set()
        snapshot = await operations.stream_snapshot(user_scope, initial_ids, include_active=True)
        active = {episode.id: episode for episode in snapshot if episode.download_key}
        pending: dict[int, StreamEpisode] = {}

        if snapshot and (
            html := await render_updates({episode.id: episode for episode in snapshot})
        ):
            yield ServerSentEventMessage(event="progress", data=html)

        now = monotonic()
        keepalive_at = now + HEARTBEAT_SECONDS
        reconcile_at = now + RECONCILE_SECONDS
        task_reconcile_at = now + RECONCILE_SECONDS
        emit_at = now + PROGRESS_INTERVAL
        expires_at = now + STREAM_LIFETIME

        while True:
            deadlines = [keepalive_at, expires_at, task_reconcile_at]
            if active or pending:
                deadlines.append(emit_at)
            if active:
                deadlines.append(reconcile_at)

            message = await pubsub.get_message(timeout=max(0.0, min(deadlines) - monotonic()))
            now = monotonic()
            if now >= expires_at:
                return

            notification = _notification_event(message, user_scope.user_id)
            if notification == "history-changed":
                yield ServerSentEventMessage(event="history-changed", data="{}")
            elif isinstance(notification, TaskNotification):
                latest_tasks[notification.id] = notification.status
                yield ServerSentEventMessage(event="task", data=notification.model_dump_json())

            if now >= task_reconcile_at:
                task_reconcile_at = now + RECONCILE_SECONDS
                try:
                    notifications = await owner_notifications(user_scope.user_id)
                    for task_state in notifications:
                        if latest_tasks.get(task_state.id) != task_state.status:
                            latest_tasks[task_state.id] = task_state.status
                            yield ServerSentEventMessage(
                                event="task", data=task_state.model_dump_json()
                            )
                except Exception:
                    logger.exception("Unable to reconcile background task notifications")

            changed = _changed_ids(message, user_scope.user_id)
            reconcile = bool(active) and now >= reconcile_at
            was_active = bool(active)
            if reconcile:
                changed.update(active)

            if changed:
                records = await operations.stream_snapshot(
                    user_scope, changed, include_active=reconcile
                )
                for changed_id in changed:
                    active.pop(changed_id, None)
                    pending.pop(changed_id, None)
                pending.update((episode.id, episode) for episode in records)
                active.update((episode.id, episode) for episode in records if episode.download_key)
                for removed_id in changed - pending.keys():
                    latest.pop(removed_id, None)
                if reconcile or (active and not was_active):
                    reconcile_at = now + RECONCILE_SECONDS

            if (active or pending) and now >= emit_at:
                emit_at = now + PROGRESS_INTERVAL
                html = await render_updates(active | pending)
                pending.clear()
                if html:
                    yield ServerSentEventMessage(event="progress", data=html)

            if now >= keepalive_at:
                keepalive_at = now + HEARTBEAT_SECONDS
                yield ServerSentEventMessage(comment="keepalive", data=None)
    finally:
        await pubsub.aclose()


class ProgressEventsController(BaseViewController):
    """Serve the authenticated owner's background progress stream."""

    @get("/episodes/progress/events/")
    async def events(
        self,
        request: AppRequest,
        user_scope: NamedDependency[OwnerScope],
        settings: NamedDependency[AppSettings],
        episode_id: FromQuery[int | None] = None,
    ) -> ServerSentEvent:
        """Open an SSE stream for episode progress and task notifications."""
        return ServerSentEvent(progress_events(request, user_scope, settings, episode_id))
