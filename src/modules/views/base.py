import asyncio
import logging
from typing import Any, Protocol

from litestar import Controller
from litestar.connection import Request
from litestar.response import Template

from src.modules.common import constants as const
from src.modules.common.types import AppRequestMayBeAuthenticated
from src.modules.common.constants import AuthSkip
from src.modules.db import User
from src.modules.tasks.base import RQTask
from src.modules.services.task_notifications import (
    NOTIFICATION_TTL,
    TaskNotification,
    store_notification,
)
from src.settings.app import get_app_settings

__all__ = ("BaseViewController", "get_optional_user")
logger = logging.getLogger(__name__)


def get_optional_user(request: Request) -> User | None:
    """Return authenticated user when auth middleware populated the request scope."""
    user = request.scope.get("user")
    return user if isinstance(user, User) else None


class TaskQueueApp(Protocol):
    rq_queue: Any


class BaseViewController(Controller):
    include_in_schema = False
    default_template_name = "base.html"
    base_auth_opt: dict[str, bool] = {AuthSkip.SKIP_AUTH_API: True}
    opt = base_auth_opt

    def get_response_template(
        self,
        template_name: str,
        context: dict[str, Any],
        request: Request,
    ) -> Template:
        """Build a template response with shared base context."""
        template_name = template_name or self.default_template_name
        base = self.get_base_context(request)
        if getattr(request, "query_params", {}).get("fragment") == "1" and template_name in {
            "index.html",
            "podcasts.html",
            "podcasts_detail.html",
            "episodes.html",
            "episodes_detail.html",
        }:
            context = context | {"page_shell": "fragments/base.html"}
            template_name = f"fragments/{template_name}"

        return Template(template_name=template_name, context=(base | context))

    @staticmethod
    def get_base_context(request: AppRequestMayBeAuthenticated) -> dict[str, Any]:
        """Return context values shared by all HTML views."""
        current_user = get_optional_user(request)
        user_data: dict[str, Any] = {
            "name": None,
            "email": None,
            "avatar": None,
            "is_superuser": False,
            "is_authenticated": False,
        }
        links: dict[str, Any] = {}
        app_settings = get_app_settings()
        if current_user is not None:
            user_data = {
                "name": current_user.display_name,
                "email": current_user.email,
                "avatar": f"/static/img/{app_settings.default_user_avatar}",
                "is_superuser": current_user.is_superuser,
                "is_authenticated": current_user.is_authenticated,
            }
            links["admin_files"] = (
                f"{app_settings.admin.base_url}/file/list?sort_by=size&sort=desc&owner_id={current_user.id}"
            )

        return {
            "current": "home",
            "navigation": const.NAVIGATION,
            "user": user_data,
            "get_episode_status_label": const.get_episode_status_label,
            "format_duration": const.format_duration,
            "format_file_size": const.format_file_size,
            "links": links,
        }

    @classmethod
    async def _run_task(
        cls,
        app: TaskQueueApp,
        task_class: type[RQTask],
        *args: Any,
        notification: TaskNotification | None = None,
        **kwargs: Any,
    ) -> None:
        """Run a task asynchronously."""
        logger.info("RUN task %s", task_class)
        task = task_class()
        task.notification = notification
        kwargs["job_id"] = (
            notification.job_id
            if notification is not None
            else task_class.get_job_id(*args, **kwargs)
        )
        if notification is not None:
            await store_notification(notification)
            kwargs["result_ttl"] = NOTIFICATION_TTL
            kwargs["failure_ttl"] = NOTIFICATION_TTL
        try:
            await asyncio.to_thread(app.rq_queue.enqueue, task, *args, **kwargs)
        except Exception:
            if notification is not None:
                try:
                    await store_notification(notification.model_copy(update={"status": "error"}))
                except Exception:
                    logger.exception("Unable to record task queue failure")
            raise
