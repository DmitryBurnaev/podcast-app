from litestar import Request, delete, get, post, put
from litestar.di import NamedDependency
from litestar.params import FromPath, MultipartBody
from litestar.status_codes import HTTP_201_CREATED, HTTP_204_NO_CONTENT

from src.modules.common.constants import SourceType
from src.modules.api.base import BaseApiController
from src.modules.common.exceptions import (
    NotFoundAPIError,
    StateConflictAPIError,
)
from src.modules.db.models.podcasts import Cookie
from src.modules.db.repositories import CookieRepository, EpisodeRepository
from src.modules.common.types import OwnerScope
from src.modules.db.services import SASessionUOW
from src.modules.schemas.cookies import CookieResponse
from src.modules.services.cookies import parse_cookie_form
from src.modules.utils.common import utcnow


class CookieAPIController(BaseApiController):
    path = "/api/cookies"
    tags = ["Cookies"]

    @get("/")
    async def get_list(self, user_scope: NamedDependency[OwnerScope]) -> list[CookieResponse]:
        """Return the latest cookie for each source type owned by the current user."""
        async with SASessionUOW() as uow:
            cookie_repository = CookieRepository(uow.session, scope=user_scope)
            # TODO: paginate response
            cookies = await cookie_repository.all()

        latest_by_source: dict[SourceType, Cookie] = {}
        for cookie in sorted(cookies, key=lambda item: (item.created_at, item.id), reverse=True):
            latest_by_source.setdefault(cookie.source_type, cookie)

        return [
            CookieResponse.model_validate(cookie)
            for cookie in sorted(latest_by_source.values(), key=lambda item: item.source_type)
        ]

    @post("/", status_code=HTTP_201_CREATED)
    async def create(
        self,
        user_scope: NamedDependency[OwnerScope],
        data: MultipartBody[dict[str, object]],
    ) -> CookieResponse:
        """Create an encrypted cookie file record."""
        source_type, encrypted_data = await parse_cookie_form(data)
        async with SASessionUOW() as uow:
            cookie = await CookieRepository(uow.session, scope=user_scope).create(
                source_type=source_type,
                data=encrypted_data,
                created_at=utcnow(),
                updated_at=utcnow(),
            )
            await uow.flush()
            uow.mark_for_commit()

        return CookieResponse.model_validate(cookie)

    @get("/{cookie_id:int}/")
    async def get_details(
        self,
        cookie_id: FromPath[int],
        user_scope: NamedDependency[OwnerScope],
    ) -> CookieResponse:
        """Return details for a cookie owned by the current user."""
        async with SASessionUOW() as uow:
            cookie_repository = CookieRepository(uow.session, scope=user_scope)
            cookie = await cookie_repository.first(id=cookie_id)

        if cookie is None:
            raise NotFoundAPIError(details=f"Cookie with id {cookie_id} not found")

        return CookieResponse.model_validate(cookie)

    @put("/{cookie_id:int}/")
    async def update(
        self,
        cookie_id: FromPath[int],
        request: Request,
        data: MultipartBody[dict[str, object]],
        user_scope: NamedDependency[OwnerScope],
    ) -> CookieResponse:
        """Replace an encrypted cookie file record."""
        source_type, encrypted_data = await parse_cookie_form(data)
        async with SASessionUOW() as uow:
            cookie_repository = CookieRepository(uow.session, scope=user_scope)
            cookie = await cookie_repository.first(id=cookie_id, owner_id=request.user.id)
            if cookie is None:
                raise NotFoundAPIError(details=f"Cookie with id {cookie_id} not found")

            await cookie_repository.update(
                cookie,
                source_type=source_type,
                data=encrypted_data,
                updated_at=utcnow(),
            )
            await uow.flush()
            uow.mark_for_commit()

        return CookieResponse.model_validate(cookie)

    @delete("/{cookie_id:int}/", status_code=HTTP_204_NO_CONTENT)
    async def delete(
        self,
        cookie_id: FromPath[int],
        request: Request,
        user_scope: NamedDependency[OwnerScope],
    ) -> None:
        """Delete a cookie owned by the current user."""
        async with SASessionUOW() as uow:
            cookie_repository = CookieRepository(uow.session, scope=user_scope)
            cookie = await cookie_repository.first(id=cookie_id)
            if cookie is None:
                raise NotFoundAPIError(details=f"Cookie with id {cookie_id} not found")

            linked_episodes = await EpisodeRepository(
                uow.session, scope=user_scope
            ).get_total_count(
                cookie_id=cookie_id,
                owner_id=request.user.id,
            )
            if linked_episodes:
                raise StateConflictAPIError(details="There are episodes related to this cookie.")

            await cookie_repository.delete(cookie)
            uow.mark_for_commit()
