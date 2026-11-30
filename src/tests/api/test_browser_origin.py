import pytest
from litestar.testing import RequestFactory

from src.main import PodcastApp
from src.modules.common.exceptions import ForbiddenAPIError
from src.modules.web_api.base import guard_browser_mutation


class TestBrowserOrigin:
    def test_accepts_public_https_origin_behind_http_proxy(self, app: PodcastApp) -> None:
        app.settings.site_url = "https://podcast.example:443/"
        request = RequestFactory(app=app, server="app.internal").post(
            "/web-api/podcasts/",
            headers={"Origin": "https://podcast.example", "X-Requested-With": "XMLHttpRequest"},
        )

        guard_browser_mutation(request, request.route_handler)

    @pytest.mark.parametrize(
        "origin",
        [None, "null", "https://foreign.example", "http://app.internal", "http://podcast.example"],
    )
    def test_requires_the_configured_public_origin(
        self, app: PodcastApp, origin: str | None
    ) -> None:
        app.settings.site_url = "https://podcast.example/"
        headers = {"X-Requested-With": "XMLHttpRequest"}
        if origin is not None:
            headers["Origin"] = origin
        request = RequestFactory(app=app, server="app.internal").post(
            "/web-api/podcasts/", headers=headers
        )

        with pytest.raises(ForbiddenAPIError, match="could not verify the address"):
            guard_browser_mutation(request, request.route_handler)
