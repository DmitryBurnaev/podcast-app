import pytest
from litestar.testing import RequestFactory

from src.main import PodcastApp
from src.modules.common.exceptions import ForbiddenAPIError
from src.modules.web_api.base import guard_browser_mutation


class TestBrowserOrigin:
    @pytest.mark.parametrize("origin", [None, "https://podcast.example"])
    def test_accepts_browser_same_origin_behind_http_proxy(
        self, app: PodcastApp, origin: str | None
    ) -> None:
        app.settings.site_url = "https://previous-address.example/"
        headers = {
            "Sec-Fetch-Site": "same-origin",
            "X-Requested-With": "XMLHttpRequest",
        }
        if origin is not None:
            headers["Origin"] = origin

        request = RequestFactory(app=app, server="app.internal").post(
            "/web-api/podcasts/1/episodes/", headers=headers
        )

        guard_browser_mutation(request, request.route_handler)

    @pytest.mark.parametrize("fetch_site", ["same-site", "cross-site", "none"])
    def test_rejects_browser_requests_without_same_origin_metadata(
        self, app: PodcastApp, fetch_site: str
    ) -> None:
        app.settings.site_url = "https://podcast.example/"
        headers = {
            "Origin": "https://podcast.example",
            "Sec-Fetch-Site": fetch_site,
            "X-Requested-With": "XMLHttpRequest",
        }
        request = RequestFactory(app=app, server="app.internal").post(
            "/web-api/podcasts/1/episodes/", headers=headers
        )

        with pytest.raises(ForbiddenAPIError, match="could not verify the address"):
            guard_browser_mutation(request, request.route_handler)

    def test_same_origin_metadata_still_requires_ajax(self, app: PodcastApp) -> None:
        request = RequestFactory(app=app, server="app.internal").post(
            "/web-api/podcasts/1/episodes/", headers={"Sec-Fetch-Site": "same-origin"}
        )

        with pytest.raises(ForbiddenAPIError, match="An AJAX request is required"):
            guard_browser_mutation(request, request.route_handler)

    def test_accepts_public_https_origin_behind_http_proxy(self, app: PodcastApp) -> None:
        app.settings.site_url = "https://podcast.example:443/"
        request = RequestFactory(app=app, server="app.internal").post(
            "/web-api/podcasts/",
            headers={
                "Origin": "https://podcast.example",
                "X-Requested-With": "XMLHttpRequest",
            },
        )

        guard_browser_mutation(request, request.route_handler)

    @pytest.mark.parametrize(
        "origin",
        [
            None,
            "null",
            "https://foreign.example",
            "http://app.internal",
            "http://podcast.example",
        ],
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
