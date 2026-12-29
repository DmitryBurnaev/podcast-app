"""Build the notification drawer from retained events and current resource titles."""

from src.modules.common.types import OwnerScope
from src.modules.db import SASessionUOW
from src.modules.db.repositories import EpisodeRepository, PodcastRepository
from src.modules.schemas.notifications import HistoryItem, OperationFeedback, ResourceReference
from src.modules.services.task_notifications import (
    TaskNotification,
    mark_read,
    stored_notifications,
    unread_ids,
)

_TASK_NAMES = {"rss": "RSS generation", "cover": "Cover refresh", "episode": "Episode download"}
_STATUS_LABELS = {
    "queued": "queued…",
    "running": "in progress…",
    "success": "completed.",
    "error": "failed.",
    "cancelled": "cancelled.",
}


def _task_feedback(task: TaskNotification) -> OperationFeedback:
    return OperationFeedback(
        message=f"{_TASK_NAMES[task.kind]} {_STATUS_LABELS[task.status]}",
        level=(
            "pending"
            if task.status in {"running", "queued"}
            else "error" if task.status == "error" else "success"
        ),
        resource=ResourceReference(
            kind="podcast" if task.kind == "rss" else "episode", id=task.resource_id
        ),
    )


async def notification_history(
    scope: OwnerScope, *, acknowledge: bool = False
) -> list[HistoryItem]:
    """Resolve owned resources in batches and optionally acknowledge the opening snapshot."""
    records = await stored_notifications(scope.user_id)
    if not records:
        return []

    unread = await unread_ids(scope.user_id)
    items = [
        HistoryItem(
            id=record.id,
            updated_at=record.updated_at,
            unread=record.id in unread,
            feedback=(
                _task_feedback(record) if isinstance(record, TaskNotification) else record.feedback
            ),
        )
        for record in records
    ]
    items.sort(key=lambda item: item.updated_at, reverse=True)
    resources = [item.feedback.resource for item in items if item.feedback.resource]
    if resources:
        async with SASessionUOW() as uow:
            podcasts = await PodcastRepository(uow.session, scope).notification_titles(
                {ref.id for ref in resources if ref.kind == "podcast"}
            )
            episodes = await EpisodeRepository(uow.session, scope).notification_titles(
                {ref.id for ref in resources if ref.kind == "episode"}
            )
        for item in items:
            if ref := item.feedback.resource:
                titles = podcasts if ref.kind == "podcast" else episodes
                item.title = titles.get(ref.id)
    if acknowledge and unread:
        await mark_read(scope.user_id, items[0].updated_at)

    return items
