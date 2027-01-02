import logging
from datetime import datetime, timedelta

from litestar import get as route_get, post
from litestar.di import NamedDependency
from litestar.params import FromPath, FromQuery, MultipartBody, URLEncodedBody
from litestar.response import Template
from litestar.status_codes import HTTP_200_OK
from pydantic import ValidationError

from src.modules.auth.backends import WebAuthBackend
from src.modules.common.constants import SourceType
from src.modules.common.exceptions import ImproperlyConfiguredError, InvalidParametersAPIError
from src.modules.common.types import OwnerScope
from src.modules.db import SASessionUOW
from src.modules.db.models.podcasts import Cookie
from src.modules.db.models.users import User, UserAccessToken
from src.modules.db.repositories import (
    CookieRepository,
    EpisodeRepository,
    UserAccessTokenRepository,
    UserIPRepository,
    UserRepository,
)
from src.modules.schemas.auth import ProfileUpdateRequest, UserAccessTokenCreateRequest
from src.modules.services.cookies import parse_cookie_form
from src.modules.utils.common import hash_string, utcnow
from src.modules.views.base import BaseViewController
from src.modules.common.types import AppRequest
from src.modules.web_api.base import guard_browser_mutation

IP_PAGE_SIZE = 10
logger = logging.getLogger(__name__)


class ProfileController(BaseViewController):
    """Render and manage the signed-in user's profile."""

    guards = [guard_browser_mutation]

    @route_get("/profile")
    async def get(self, request: AppRequest) -> Template:
        """Render the current user's profile page."""
        await WebAuthBackend(request).register_user_ip()
        return self.get_response_template(
            template_name="profile.html",
            context={
                "title": "Profile",
                "current": "profile",
                "current_user": request.user.display_name,
            },
            request=request,
        )

    @post("/profile/edit/", status_code=HTTP_200_OK)
    async def update_profile(
        self, request: AppRequest, data: URLEncodedBody[dict[str, str]]
    ) -> Template:
        """Update the authenticated profile after confirming the current password."""
        email = data.get("email", "").strip()
        password = data.get("password_1", "")
        confirmation = data.get("password_2", "")
        try:
            fields = ProfileUpdateRequest(
                email=email, password_1=password or None, password_2=confirmation or None
            )
        except ValidationError:
            return self._profile_form(email, error="Check the email and matching new passwords.")

        async with SASessionUOW() as uow:
            repository = UserRepository(uow.session)
            user = await repository.first(id=request.user.id, is_active=True)
            if user is None or not user.verify_password(data.get("current_password", "")):
                return self._profile_form(email, error="Current password is incorrect.")

            existing = await repository.get_by_email(str(fields.email))
            if existing is not None and existing.id != user.id:
                return self._profile_form(email, error="This email is already in use.")

            changes = {"email": str(fields.email)}
            if fields.password_1:
                changes["password"] = User.make_password(fields.password_1)
            await repository.update(user, **changes)
            uow.mark_for_commit()

        return self._profile_form(str(fields.email), message="Profile updated.")

    @staticmethod
    def _profile_form(email: str, error: str | None = None, message: str | None = None) -> Template:
        return Template(
            template_name="snippets/profile_form.html",
            context={"profile_email": email, "error": error, "message": message},
            headers={"Cache-Control": "no-store"},
        )

    @route_get("/profile/editor/")
    async def editor(
        self, view: FromQuery[str] = "cookie", source: FromQuery[str] = ""
    ) -> Template:
        """Display the requested profile editor."""
        mode = view if view in {"cookie", "token"} else "cookie"
        selected_source = source if source in {"YOUTUBE", "YANDEX"} else "YOUTUBE"
        return self._editor(mode, selected_source=selected_source)

    @staticmethod
    def _editor(mode: str, **context: object) -> Template:
        return Template(
            template_name="snippets/profile_editor.html",
            context={"editor_mode": mode, **context},
            headers={"Cache-Control": "no-store"},
        )

    @route_get("/profile/tokens/")
    async def tokens(self, user_scope: NamedDependency[OwnerScope]) -> Template:
        """Display metadata for the current user's access tokens."""
        return await self._token_panel(user_scope)

    @post("/profile/tokens/", status_code=HTTP_200_OK)
    async def create_token(
        self, user_scope: NamedDependency[OwnerScope], data: URLEncodedBody[dict[str, str]]
    ) -> Template:
        """Create a token and display its secret once."""
        try:
            fields = UserAccessTokenCreateRequest.model_validate(data)
        except ValidationError:
            return self._editor("token", error="Enter a name and a valid expiry.")
        if not fields.name.strip() or fields.expires_in_days > 36500:
            return self._editor("token", error="Enter a name and a valid expiry.")

        raw_token = UserAccessToken.generate_token()
        async with SASessionUOW() as uow:
            await UserAccessTokenRepository(uow.session, scope=user_scope).create(
                token=hash_string(raw_token),
                name=fields.name.strip(),
                expires_in=utcnow() + timedelta(days=fields.expires_in_days),
            )
            uow.mark_for_commit()
        async with SASessionUOW() as uow:
            tokens = await UserAccessTokenRepository(uow.session, scope=user_scope).all()
        return self._editor(
            "token",
            new_token=raw_token,
            tokens=sorted(tokens, key=lambda token: token.created_at, reverse=True),
            refresh_tokens=True,
        )

    @post("/profile/tokens/{token_id:int}/delete/", status_code=HTTP_200_OK)
    async def delete_token(
        self, user_scope: NamedDependency[OwnerScope], token_id: FromPath[int]
    ) -> Template:
        """Revoke one of the current user's access tokens."""
        async with SASessionUOW() as uow:
            repository = UserAccessTokenRepository(uow.session, scope=user_scope)
            token = await repository.first(id=token_id)
            if token is not None:
                await repository.delete(token)
                uow.mark_for_commit()
        return await self._token_panel(user_scope)

    @staticmethod
    async def _token_panel(scope: OwnerScope) -> Template:
        async with SASessionUOW() as uow:
            tokens = await UserAccessTokenRepository(uow.session, scope=scope).all()
        return Template(
            template_name="snippets/profile_tokens.html",
            context={
                "tokens": sorted(tokens, key=lambda token: token.created_at, reverse=True),
            },
            headers={"Cache-Control": "no-store"},
        )

    @route_get("/profile/ips/")
    async def ips(self, user_scope: NamedDependency[OwnerScope]) -> Template:
        """Display the current user's hashed IP history."""
        return await self._ip_panel(user_scope)

    @route_get("/profile/ips/more/")
    async def more_ips(
        self,
        user_scope: NamedDependency[OwnerScope],
        before: FromQuery[datetime],
        before_id: FromQuery[int],
    ) -> Template:
        """Load the next group of hashed IP history entries."""
        return await self._ip_panel(user_scope, before=before, before_id=before_id)

    @post("/profile/ips/{ip_id:int}/delete/", status_code=HTTP_200_OK)
    async def delete_ip(
        self,
        user_scope: NamedDependency[OwnerScope],
        ip_id: FromPath[int],
    ) -> Template:
        """Remove an address from the current user's history."""
        async with SASessionUOW() as uow:
            await UserIPRepository(uow.session, scope=user_scope).delete_by_ids([ip_id])
            uow.mark_for_commit()
        return Template(template_name="snippets/profile_ip_deleted.html", context={})

    @staticmethod
    async def _ip_panel(
        scope: OwnerScope, *, before: datetime | None = None, before_id: int | None = None
    ) -> Template:
        async with SASessionUOW() as uow:
            repository = UserIPRepository(uow.session, scope=scope)
            ips = await repository.history_page(IP_PAGE_SIZE + 1, before, before_id)
        return Template(
            template_name=(
                "snippets/profile_ip_rows.html" if before else "snippets/profile_ips.html"
            ),
            context={"ips": ips[:IP_PAGE_SIZE], "has_more": len(ips) > IP_PAGE_SIZE},
            headers={"Cache-Control": "no-store"},
        )

    @route_get("/profile/cookies/")
    async def cookies(self, user_scope: NamedDependency[OwnerScope]) -> Template:
        """Render the current user's source cookie files."""
        return await self._cookie_panel(user_scope)

    @post("/profile/cookies/", status_code=HTTP_200_OK)
    async def upload_cookie(
        self, user_scope: NamedDependency[OwnerScope], data: MultipartBody[dict[str, object]]
    ) -> Template:
        """Upload or replace the current cookie file for a source."""
        try:
            source_type, encrypted_data = await parse_cookie_form(data)
        except InvalidParametersAPIError:
            source = data.get("source_type")
            selected = source if source in ("YOUTUBE", "YANDEX") else "YOUTUBE"
            return self._editor(
                "cookie",
                selected_source=selected,
                error="Select a source and a UTF-8 cookie file.",
            )
        except ImproperlyConfiguredError:
            logger.error("Cannot upload source cookies: encryption is not configured")
            source = data.get("source_type")
            selected = source if source in ("YOUTUBE", "YANDEX") else "YOUTUBE"
            return self._editor(
                "cookie",
                selected_source=selected,
                error="Cookie storage is not configured. Contact your administrator.",
            )

        if source_type not in (SourceType.YOUTUBE, SourceType.YANDEX):
            return self._editor("cookie", error="Select a supported source.")

        async with SASessionUOW() as uow:
            repository = CookieRepository(uow.session, scope=user_scope)
            cookie = await repository.latest_for_source(source_type)
            if cookie:
                await repository.update(cookie, data=encrypted_data, updated_at=utcnow())
            else:
                await repository.create(source_type=source_type, data=encrypted_data)
            uow.mark_for_commit()

        cookies = await self._latest_cookies(user_scope)
        return self._editor(
            "cookie",
            message="Cookie file saved.",
            selected_source=source_type,
            cookies=cookies,
            refresh_cookies=True,
        )

    @post("/profile/cookies/{source_type:str}/delete/", status_code=HTTP_200_OK)
    async def delete_cookie(
        self, user_scope: NamedDependency[OwnerScope], source_type: FromPath[str]
    ) -> Template:
        """Remove a source's cookie files unless an episode still references them."""
        try:
            source = SourceType(source_type.upper())
        except ValueError:
            return await self._cookie_panel(user_scope, "Unknown source.")

        async with SASessionUOW() as uow:
            repository = CookieRepository(uow.session, scope=user_scope)
            cookies = await repository.all(source_type=source)
            episodes = EpisodeRepository(uow.session, scope=user_scope)
            for cookie in cookies:
                if await episodes.get_total_count(cookie_id=cookie.id):
                    return await self._cookie_panel(
                        user_scope, "This file is linked to episodes. Remove those episodes first."
                    )
            await repository.delete_by_ids([cookie.id for cookie in cookies])
            uow.mark_for_commit()

        return await self._cookie_panel(user_scope, message="Cookie file deleted.")

    @staticmethod
    async def _cookie_panel(
        scope: OwnerScope, error: str | None = None, message: str | None = None
    ) -> Template:
        latest = await ProfileController._latest_cookies(scope)
        return Template(
            template_name="snippets/profile_cookies.html",
            context={"cookies": latest, "error": error, "message": message},
            headers={"Cache-Control": "no-store"},
        )

    @staticmethod
    async def _latest_cookies(scope: OwnerScope) -> dict[SourceType, Cookie]:
        async with SASessionUOW() as uow:
            cookies = await CookieRepository(uow.session, scope=scope).all()
        latest: dict[SourceType, Cookie] = {}
        for cookie in sorted(cookies, key=lambda item: (item.created_at, item.id), reverse=True):
            latest.setdefault(cookie.source_type, cookie)
        return latest
