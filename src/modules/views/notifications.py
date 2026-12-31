"""Authenticated HTMX fragments for the notification drawer."""

from datetime import UTC, datetime

from litestar import get, post
from litestar.di import NamedDependency
from litestar.response import Template
from litestar.status_codes import HTTP_200_OK

from src.modules.common.types import OwnerScope
from src.modules.services.notification_history import notification_history
from src.modules.services.task_notifications import unread_count
from src.modules.views.base import BaseViewController
from src.modules.web_api.base import guard_browser_mutation


class NotificationFragmentsController(BaseViewController):
    """Render the current user's badge and notification list."""

    path = "/notifications"
    guards = [guard_browser_mutation]

    @get("/count/")
    async def count(self, user_scope: NamedDependency[OwnerScope]) -> Template:
        """Refresh only the badge while the drawer is closed."""
        return Template(
            template_name="snippets/notification_count.html",
            context={"count": await unread_count(user_scope.user_id)},
            headers={"Cache-Control": "no-store"},
        )

    @get("/")
    async def history(self, user_scope: NamedDependency[OwnerScope]) -> Template:
        """Refresh the list without acknowledging incoming results."""
        return await self._panel(user_scope, acknowledge=False)

    @post("/open/", status_code=HTTP_200_OK)
    async def open_drawer(self, user_scope: NamedDependency[OwnerScope]) -> Template:
        """Acknowledge the opening snapshot and display its original markers."""
        return await self._panel(user_scope, acknowledge=True)

    @staticmethod
    async def _panel(scope: OwnerScope, *, acknowledge: bool) -> Template:
        items = await notification_history(scope, acknowledge=acknowledge)
        return Template(
            template_name="snippets/notification_history.html",
            context={
                "items": items,
                "count": 0 if acknowledge else sum(item.unread for item in items),
                "opening": acknowledge,
                "timestamps": {
                    item.id: datetime.fromtimestamp(item.updated_at, UTC).isoformat()
                    for item in items
                },
            },
            headers={"Cache-Control": "no-store"},
        )
