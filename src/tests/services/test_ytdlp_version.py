from unittest.mock import AsyncMock

import httpx
import pytest
from redis.exceptions import RedisError

from src.modules.services import ytdlp_version as service
from src.tests.fakes import FakeRedis


class TestYtdlpVersionInfo:
    @pytest.mark.parametrize(
        ("installed", "latest", "expected"),
        [
            ("2026.2.9", "2026.2.10", True),
            ("2026.2.10", "2026.2.10", False),
            ("2026.2.10", "2026.2.9", False),
            ("2026.2.10rc1", "2026.2.10", True),
        ],
    )
    async def test_compares_runtime_version(
        self, monkeypatch: pytest.MonkeyPatch, installed: str, latest: str, expected: bool
    ) -> None:
        lookup = AsyncMock(return_value=latest)
        monkeypatch.setattr(
            service, "version", lambda name: installed if name == "yt-dlp" else "unexpected"
        )
        monkeypatch.setattr(service, "_latest_version", lookup)

        info = await service.get_ytdlp_version_info()

        assert info == service.YtdlpVersionInfo(installed, latest, expected)

    async def test_caches_pypi_response(
        self, monkeypatch: pytest.MonkeyPatch, mocked_redis: FakeRedis
    ) -> None:
        response = httpx.Response(
            200,
            json={"info": {"version": "2026.2.10"}},
            request=httpx.Request("GET", service.PYPI_URL),
        )
        get = AsyncMock(return_value=response)
        monkeypatch.setattr(httpx.AsyncClient, "get", get)

        assert await service._latest_version() == "2026.2.10"
        assert await service._latest_version() == "2026.2.10"
        get.assert_awaited_once_with(service.PYPI_URL)
        assert mocked_redis.set_calls == [(service.CACHE_KEY, "2026.2.10", service.CACHE_TTL)]

    @pytest.mark.parametrize("error", [httpx.ConnectError("offline"), httpx.ReadTimeout("timeout")])
    async def test_pypi_failure_keeps_installed_version(
        self, monkeypatch: pytest.MonkeyPatch, mocked_redis: FakeRedis, error: Exception
    ) -> None:
        monkeypatch.setattr(service, "version", lambda _: "2026.1.1")
        monkeypatch.setattr(httpx.AsyncClient, "get", AsyncMock(side_effect=error))

        assert await service.get_ytdlp_version_info() == service.YtdlpVersionInfo("2026.1.1")
        assert mocked_redis.set_calls == []

    async def test_redis_failure_does_not_prevent_lookup(
        self, monkeypatch: pytest.MonkeyPatch, mocked_redis: FakeRedis
    ) -> None:
        monkeypatch.setattr(
            service.RedisClient, "async_get", AsyncMock(side_effect=RedisError("offline"))
        )
        response = httpx.Response(
            200,
            json={"info": {"version": "2026.2.10"}},
            request=httpx.Request("GET", service.PYPI_URL),
        )
        monkeypatch.setattr(httpx.AsyncClient, "get", AsyncMock(return_value=response))

        assert await service._latest_version() == "2026.2.10"

    @pytest.mark.parametrize("payload", [{}, {"info": {"version": "invalid"}}])
    async def test_invalid_pypi_response_is_ignored(
        self, monkeypatch: pytest.MonkeyPatch, mocked_redis: FakeRedis, payload: dict[str, object]
    ) -> None:
        response = httpx.Response(200, json=payload, request=httpx.Request("GET", service.PYPI_URL))
        monkeypatch.setattr(httpx.AsyncClient, "get", AsyncMock(return_value=response))

        assert await service._latest_version() is None
        assert mocked_redis.set_calls == []

    async def test_missing_package_metadata_is_handled(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def missing_version(name: str) -> str:
            raise service.PackageNotFoundError(name)

        monkeypatch.setattr(service, "version", missing_version)

        assert await service.get_ytdlp_version_info() == service.YtdlpVersionInfo("Unknown")
