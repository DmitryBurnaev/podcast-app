import logging
from datetime import timedelta
from typing import cast, Any

from sqladmin import expose
from starlette.responses import RedirectResponse, Response
from starlette.exceptions import HTTPException
from starlette.requests import Request

from src.modules.services.task_notifications import clear_notifications
from src.modules.services.email import send_invitation_email
from src.modules.db.repositories import UserInviteRepository
from src.settings.app import get_app_settings
from src.modules.admin.forms import UserAdminForm, ReadOnlyTextField
from src.modules.db import SASessionUOW, UserRepository
from src.modules.db.models import UserInvite, UserSession, UserIP, UserAccessToken
from src.modules.admin.views.base import BaseModelView, FormDataType
from src.modules.db.models import User
from src.modules.utils.common import utcnow
from src.modules.admin.utils import (
    format_instance_details_link,
    format_datetime,
    format_bool,
    format_invite_link,
    register_error_alert,
    register_success_alert,
)

__all__ = (
    "UserAdminView",
    "UserInviteAdminView",
    "UserSessionAdminView",
    "UserIPAdminView",
    "UserAccessTokenAdminView",
)
logger = logging.getLogger(__name__)


class UserAdminView(BaseModelView, model=User):
    """Provides logic for users' creation/updating"""

    form = UserAdminForm
    edit_template = "user_edit.html"
    icon = "fa-solid fa-person-drowning"
    column_list = (User.id, User.is_active, User.is_superuser)
    column_details_list = (User.id, User.email, User.is_active, User.is_superuser)
    column_searchable_list = (User.email,)
    column_sortable_list = (User.id, User.email)
    column_default_sort = (User.id, True)
    column_formatters = {
        User.id: format_instance_details_link,
        User.is_active: format_bool,
        User.is_superuser: format_bool,
    }
    column_labels = {
        User.id: "User",
        User.is_active: "Active",
        User.is_superuser: "Admin",
    }

    @expose("/clear-notifications/{pk:int}", methods=["POST"])
    async def clear_notifications(self, request: Request) -> Response:
        """Clear notification history for the selected user after confirmation."""
        user = await self.get_object_for_edit(request)
        if user is None:
            raise HTTPException(status_code=404, detail="User not found")

        if not await self.check_can_edit(request, user):
            raise HTTPException(status_code=403)

        try:
            await clear_notifications(user.id)
        except Exception:
            logger.exception("Unable to clear notifications for user %s", user.id)
            register_error_alert(
                "Notification cleanup failed", "Please try again later.", request=request
            )
        else:
            register_success_alert(
                "Notifications cleared", f"History cleared for user #{user.id}.", request=request
            )
        return RedirectResponse(
            request.url_for("admin:edit", identity=self.identity, pk=user.id), status_code=303
        )

    async def insert_model(self, request: Request, data: FormDataType) -> Any:
        """Create a new user and insert it into the database"""

        raw_password: str | None = str(data.get("new_password") or "")
        if raw_password:
            data["password"] = User.make_password(str(raw_password))
        else:
            raise HTTPException(status_code=400, detail="Password required")

        await self._validate_email(email=cast(str, data.get("email")))

        return await super().insert_model(request, data)

    async def update_model(self, request: Request, pk: str, data: FormDataType) -> Any:
        """Update an existing user and insert it into the database (username can't be changed)"""

        data.pop("username", None)
        raw_password = data.pop("new_password", None)
        data.pop("repeat_password", None)
        if raw_password:
            data["password"] = User.make_password(str(raw_password))

        return await super().update_model(request, pk, data)

    @staticmethod
    async def _validate_email(email: str) -> None:
        async with SASessionUOW() as uow:
            user_repo = UserRepository(session=uow.session)
            exists_user = await user_repo.get_by_email(email)
            if exists_user is not None:
                raise HTTPException(status_code=400, detail="Username already taken")


class UserInviteAdminView(BaseModelView, model=UserInvite):
    """Configure list and creation screens for user invitations."""

    name = "Invite"
    name_plural = "Invites"
    icon = "fa-solid fa-envelope-open-text"
    column_list = (
        UserInvite.id,
        UserInvite.is_applied,
        UserInvite.token,
        UserInvite.expired_at,
        UserInvite.created_at,
    )
    form_columns = (
        UserInvite.id,
        UserInvite.email,
        # UserInvite.token,
        UserInvite.is_applied,
        UserInvite.expired_at,
    )
    form_overrides = {"token": ReadOnlyTextField}
    column_searchable_list = (UserInvite.email,)
    column_sortable_list = (UserInvite.id, UserInvite.email, UserInvite.created_at)
    column_default_sort = (UserInvite.id, True)
    column_formatters = {
        UserInvite.id: format_instance_details_link,
        UserInvite.is_applied: format_bool,
        UserInvite.created_at: format_datetime,
        UserInvite.expired_at: format_datetime,
        UserInvite.token: format_invite_link,
    }
    column_labels = {
        UserInvite.id: "Invite",
        UserInvite.token: "Token",
        UserInvite.is_applied: "Applied",
        UserInvite.expired_at: "Expired At",
        UserInvite.created_at: "Created At",
    }

    async def insert_model(self, request: Request, data: FormDataType) -> Any:
        """Create a new invite if email isn't already taken"""
        email = data.get("email", None)
        async with SASessionUOW() as uow:
            invite_repository = UserInviteRepository(uow.session)
            invite = await invite_repository.first(email=email)
            if invite is not None:
                raise HTTPException(status_code=400, detail="Email already taken")

        settings = get_app_settings()
        token: str = UserInvite.generate_token()
        expired_at = utcnow() + timedelta(seconds=settings.invite_link_expires_in)
        data.update(
            {
                "token": token,
                "expired_at": expired_at,
            }
        )
        invite = await super().insert_model(request, data)
        await send_invitation_email(
            email=invite.email,
            token=invite.token,
            settings=settings,
        )
        return invite


class UserSessionAdminView(BaseModelView, model=UserSession):
    """Configure list and edit screens for authenticated user sessions."""

    name = "Session"
    name_plural = "Sessions"
    icon = "fa-solid fa-right-to-bracket"
    can_create = False
    column_list = (
        UserSession.id,
        UserSession.public_id,
        UserSession.user_id,
        UserSession.is_active,
        UserSession.expired_at,
        UserSession.refreshed_at,
        UserSession.created_at,
    )
    form_columns = (
        UserSession.public_id,
        UserSession.user_id,
        UserSession.is_active,
        UserSession.expired_at,
        UserSession.refreshed_at,
    )
    column_searchable_list = (UserSession.public_id,)
    column_sortable_list = (
        UserSession.id,
        UserSession.user_id,
        UserSession.expired_at,
        UserSession.refreshed_at,
        UserSession.created_at,
    )
    column_default_sort = (UserSession.id, True)
    column_formatters = {
        UserSession.id: format_instance_details_link,
        UserSession.is_active: format_bool,
        UserSession.expired_at: format_datetime,
        UserSession.refreshed_at: format_datetime,
        UserSession.created_at: format_datetime,
    }
    column_labels = {
        UserSession.id: "ID",
        UserSession.public_id: "Public ID",
        UserSession.user_id: "User",
        UserSession.is_active: "Active",
        UserSession.expired_at: "Expires At",
        UserSession.refreshed_at: "Refreshed At",
        UserSession.created_at: "Created At",
    }


class UserIPAdminView(BaseModelView, model=UserIP):
    """Configure list and edit screens for recorded user IP addresses."""

    name = "User IP"
    name_plural = "User IPs"
    icon = "fa-solid fa-network-wired"
    can_create = False
    column_list = (
        UserIP.id,
        UserIP.hashed_address,
        UserIP.user_id,
        UserIP.registered_by,
        UserIP.created_at,
    )
    form_columns = (UserIP.hashed_address, UserIP.user_id, UserIP.registered_by)
    column_searchable_list = (UserIP.hashed_address, UserIP.registered_by)
    column_sortable_list = (
        UserIP.id,
        UserIP.user_id,
        UserIP.registered_by,
        UserIP.created_at,
    )
    column_default_sort = (UserIP.id, True)
    column_formatters = {
        UserIP.id: format_instance_details_link,
        UserIP.created_at: format_datetime,
    }
    column_labels = {
        UserIP.id: "ID",
        UserIP.hashed_address: "Hashed Address",
        UserIP.user_id: "User",
        UserIP.registered_by: "Registered By",
        UserIP.created_at: "Created At",
    }


class UserAccessTokenAdminView(BaseModelView, model=UserAccessToken):
    """Configure list and edit screens for user API access tokens."""

    name = "Access Token"
    name_plural = "Access Tokens"
    icon = "fa-solid fa-key"
    can_create = False
    column_list = (
        UserAccessToken.id,
        UserAccessToken.name,
        UserAccessToken.user_id,
        UserAccessToken.enabled,
        UserAccessToken.expires_in,
        UserAccessToken.created_at,
    )
    form_columns = (
        UserAccessToken.name,
        UserAccessToken.user_id,
        UserAccessToken.enabled,
        UserAccessToken.expires_in,
    )
    column_searchable_list = (UserAccessToken.name,)
    column_sortable_list = (
        UserAccessToken.id,
        UserAccessToken.name,
        UserAccessToken.user_id,
        UserAccessToken.expires_in,
        UserAccessToken.created_at,
    )
    column_default_sort = (UserAccessToken.id, True)
    column_formatters = {
        UserAccessToken.id: format_instance_details_link,
        UserAccessToken.enabled: format_bool,
        UserAccessToken.expires_in: format_datetime,
        UserAccessToken.created_at: format_datetime,
    }
    column_labels = {
        UserAccessToken.id: "ID",
        UserAccessToken.name: "Name",
        UserAccessToken.user_id: "User",
        UserAccessToken.enabled: "Enabled",
        UserAccessToken.expires_in: "Expires At",
        UserAccessToken.created_at: "Created At",
    }
