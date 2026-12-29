"""Authenticated browser operations for the notification drawer."""

from litestar import get, post
from litestar.di import NamedDependency
from litestar.params import JSONBody
from litestar.status_codes import HTTP_200_OK, HTTP_204_NO_CONTENT

from src.modules.common.types import OwnerScope
from src.modules.schemas.notifications import HistoryItem, OperationFeedback
from src.modules.services.notification_history import notification_history
from src.modules.services.task_notifications import store_feedback, unread_count
from src.modules.web_api.base import WebJSONController


class NotificationWebController(WebJSONController):
    """Expose history and read state only for the authenticated user."""

    path = "/web-api/notifications"

    @get("/count/")
    async def count(self, user_scope: NamedDependency[OwnerScope]) -> int:
        """Get the unread count without resolving resource titles."""
        return await unread_count(user_scope.user_id)

    @get("/")
    async def history(self, user_scope: NamedDependency[OwnerScope]) -> list[HistoryItem]:
        """Refresh an open drawer without consuming new notifications."""
        return await notification_history(user_scope)

    @post("/open/", status_code=HTTP_200_OK)
    async def open_drawer(self, user_scope: NamedDependency[OwnerScope]) -> list[HistoryItem]:
        """Return the snapshot with its original unread markers and acknowledge it."""
        return await notification_history(user_scope, acknowledge=True)

    @post("/", status_code=HTTP_204_NO_CONTENT)
    async def record(
        self, user_scope: NamedDependency[OwnerScope], data: JSONBody[OperationFeedback]
    ) -> None:
        """Save operation feedback from the authenticated browser."""
        await store_feedback(user_scope.user_id, data)
