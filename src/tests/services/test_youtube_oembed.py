from unittest.mock import AsyncMock

import httpx
import pytest

from src.modules.common.constants import SourceType
from src.modules.services import youtube_oembed
from src.modules.utils.common import SourceInfo

SOURCE_URL = "https://www.youtube.com/watch?v=abcDEF12345"


class TestYouTubeOembed:
    @pytest.mark.parametrize(
        "thumbnail", ["https://i.ytimg.com/vi/abcDEF12345/hqdefault.jpg", None]
    )
    async def test_extracts_available_metadata(
        self, monkeypatch: pytest.MonkeyPatch, thumbnail: str | None
    ) -> None:
        response = httpx.Response(
            200,
            json={"title": "Video title", "author_name": "Channel", "thumbnail_url": thumbnail},
            request=httpx.Request("GET", youtube_oembed.OEMBED_URL),
        )
        get = AsyncMock(return_value=response)
        monkeypatch.setattr(httpx.AsyncClient, "get", get)

        info = await youtube_oembed.get_youtube_oembed_info(
            SourceInfo(id="abcDEF12345", type=SourceType.YOUTUBE, url=SOURCE_URL)
        )

        assert info is not None
        assert info.title == "Video title"
        assert info.author == "Channel"
        assert info.thumbnail_url == (thumbnail or "")
        assert info.watch_url == SOURCE_URL
        assert info.description is None
        assert info.length == 0
        assert info.chapters == []
        get.assert_awaited_once_with(
            youtube_oembed.OEMBED_URL, params={"url": SOURCE_URL, "format": "json"}
        )

    @pytest.mark.parametrize("payload", [{}, {"title": " "}, [], {"title": 7}])
    async def test_missing_usable_title_fails(
        self, monkeypatch: pytest.MonkeyPatch, payload: object
    ) -> None:
        response = httpx.Response(
            200, json=payload, request=httpx.Request("GET", youtube_oembed.OEMBED_URL)
        )
        monkeypatch.setattr(httpx.AsyncClient, "get", AsyncMock(return_value=response))
        assert (
            await youtube_oembed.get_youtube_oembed_info(
                SourceInfo(id="abcDEF12345", type=SourceType.YOUTUBE, url=SOURCE_URL)
            )
            is None
        )

    @pytest.mark.parametrize("error", [httpx.ReadTimeout("timeout"), httpx.ConnectError("offline")])
    async def test_network_failure_returns_none(
        self, monkeypatch: pytest.MonkeyPatch, error: Exception
    ) -> None:
        monkeypatch.setattr(httpx.AsyncClient, "get", AsyncMock(side_effect=error))
        assert (
            await youtube_oembed.get_youtube_oembed_info(
                SourceInfo(id="abcDEF12345", type=SourceType.YOUTUBE, url=SOURCE_URL)
            )
            is None
        )

    async def test_rejects_untrusted_thumbnail(self, monkeypatch: pytest.MonkeyPatch) -> None:
        response = httpx.Response(
            200,
            json={"title": "Title", "thumbnail_url": "http://127.0.0.1/image"},
            request=httpx.Request("GET", youtube_oembed.OEMBED_URL),
        )
        monkeypatch.setattr(httpx.AsyncClient, "get", AsyncMock(return_value=response))
        info = await youtube_oembed.get_youtube_oembed_info(
            SourceInfo(id="abcDEF12345", type=SourceType.YOUTUBE, url=SOURCE_URL)
        )
        assert info is not None
        assert info.thumbnail_url == ""
