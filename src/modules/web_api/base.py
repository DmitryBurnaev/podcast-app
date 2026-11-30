from typing import TYPE_CHECKING, cast
from urllib.parse import SplitResult, urlsplit

from litestar import Controller
from litestar.connection import ASGIConnection
from litestar.handlers import BaseRouteHandler

from src.modules.common.constants import AuthSkip
from src.modules.common.exceptions import ForbiddenAPIError

if TYPE_CHECKING:
    from src.main import PodcastApp


def _origin_address(url: SplitResult) -> tuple[str, str | None, int | None]:
    port = url.port
    if port is None:
        port = {"http": 80, "https": 443}.get(url.scheme)

    return url.scheme, url.hostname, port


def _matches_origin(origin: str, expected_url: str) -> bool:
    try:
        parsed = urlsplit(origin)
        return (
            parsed.scheme in {"http", "https"}
            and parsed.hostname is not None
            and parsed.username is None
            and parsed.password is None
            and parsed.path in {"", "/"}
            and not parsed.query
            and not parsed.fragment
            and _origin_address(parsed) == _origin_address(urlsplit(expected_url))
        )
    except ValueError:
        return False


def guard_browser_mutation(connection: ASGIConnection, _: BaseRouteHandler) -> None:
    """Cookie mutations require an explicit same-origin AJAX request."""
    if connection.scope.get("method") in {"GET", "HEAD", "OPTIONS"}:
        return
    if connection.headers.get("X-Requested-With") != "XMLHttpRequest":
        raise ForbiddenAPIError(details="An AJAX request is required.")

    # The browser compares origins using the public address, independently of the proxy.
    fetch_site = connection.headers.get("Sec-Fetch-Site")
    if fetch_site == "same-origin":
        return

    if fetch_site is None:
        settings = cast("PodcastApp", connection.app).settings
        expected_url = (
            settings.site_url
            if "site_url" in settings.model_fields_set
            else str(connection.base_url)
        )
        if _matches_origin(connection.headers.get("Origin", ""), expected_url):
            return

    raise ForbiddenAPIError(
        message="The app could not verify the address of this page.",
        details="Open the app at its usual address, reload the page, and try again.",
    )


class WebJSONController(Controller):
    include_in_schema = False
    opt = {AuthSkip.SKIP_AUTH_API: True}
    guards = [guard_browser_mutation]
