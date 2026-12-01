import hashlib
import mimetypes
from typing import ClassVar

from litestar import Request
from litestar.exceptions import NotFoundException
from litestar.response import File, Response

from src.modules.auth.backends import WebAuthBackend
from src.modules.common.constants import AuthSkip
from src.modules.common.exceptions import (
    AuthCredentialsInvalidError,
    AuthMissingCredentialsError,
    SignatureExpiredError,
)
from src.modules.common.types import OwnerScope
from src.modules.db import SASessionUOW
from src.modules.db.models import Episode, Podcast
from src.modules.db.repositories import FileRepository
from src.modules.services.cover import CoverService
from src.modules.views.base import BaseViewController

NO_STORE = "private, no-store"


class CoverController(BaseViewController):
    """Authorize a cover request, then serve the image outside the DB transaction."""

    opt = {**BaseViewController.base_auth_opt, AuthSkip.SKIP_AUTH_WEB: True}
    cache_dir_prefix: ClassVar[str]
    cache_file_prefix: ClassVar[str]

    async def cover_response(
        self, request: Request, parent: type[Podcast] | type[Episode], parent_id: int
    ) -> Response:
        try:
            identity = WebAuthBackend(request).decode_session_cookie()
        except AuthCredentialsInvalidError, AuthMissingCredentialsError, SignatureExpiredError:
            return self._cover_not_found()

        async with SASessionUOW() as uow:
            image = await FileRepository(
                uow.session, scope=OwnerScope(identity.user_id)
            ).get_cover_for(parent, parent_id, identity.session_id)

        if image is None:
            return self._cover_not_found()

        try:
            cached_path = await CoverService().get_or_download(
                file_obj=image,
                cache_dir_prefix=self.cache_dir_prefix,
                cache_file_prefix=self.cache_file_prefix,
            )
            stat_result = cached_path.stat()
        except NotFoundException, FileNotFoundError:
            return self._cover_not_found()

        headers = {"Cache-Control": NO_STORE}
        if parent is Podcast:
            fingerprint = f"{cached_path.name}:{stat_result.st_mtime_ns}:{stat_result.st_size}"
            etag = f'"{hashlib.sha256(fingerprint.encode()).hexdigest()}"'
            headers = {"Cache-Control": "private, no-cache", "ETag": f"W/{etag}"}
            candidates = request.headers.get("If-None-Match", "").split(",")
            if any(candidate.strip().removeprefix("W/") in {"*", etag} for candidate in candidates):
                return Response(content=None, status_code=304, headers=headers)

        media_type, _ = mimetypes.guess_type(str(cached_path))
        return File(
            path=cached_path,
            filename=image.name,
            media_type=media_type or "application/octet-stream",
            headers=headers,
            stat_result=stat_result,
        )

    @staticmethod
    def _cover_not_found() -> Response:
        return Response(content=None, status_code=404, headers={"Cache-Control": NO_STORE})
