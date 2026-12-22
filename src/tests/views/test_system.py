from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.modules.services.ytdlp_version import YtdlpVersionInfo
from src.modules.views.system import AboutController


def _controller() -> AboutController:
    return AboutController.__new__(AboutController)


async def _get(
    controller: AboutController,
    request: SimpleNamespace,
    settings: SimpleNamespace,
) -> object:
    return await AboutController.get.fn(controller, request, settings)


class TestAboutController:
    @pytest.mark.parametrize("proxy_url", [None, "socks5://user:password@proxy.example:1080"])
    async def test_get__passes_context_to_template(
        self, monkeypatch: pytest.MonkeyPatch, proxy_url: str | None
    ) -> None:
        version_info = YtdlpVersionInfo("2026.1.1", "2026.2.1", True)
        monkeypatch.setattr(
            "src.modules.views.system.get_ytdlp_version_info", AsyncMock(return_value=version_info)
        )
        request = SimpleNamespace()
        settings = SimpleNamespace(
            app_version="test-version",
            app_release_url="https://github.com/owner/podcast-app/releases/tag/test-version",
            http_proxy_url=proxy_url,
        )
        template = object()
        controller = _controller()
        controller.get_response_template = Mock(return_value=template)

        result = await _get(controller, request, settings)

        assert result is template
        controller.get_response_template.assert_called_once_with(
            template_name="about.html",
            context={
                "title": "About",
                "current": "about",
                "version": "test-version",
                "app_release_url": "https://github.com/owner/podcast-app/releases/tag/test-version",
                "ytdlp": version_info,
                "proxy_configured": bool(proxy_url),
            },
            request=request,
        )
