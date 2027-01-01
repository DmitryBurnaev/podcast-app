import pytest
from pydantic import SecretStr
from litestar.testing import TestClient

from src.main import PodcastApp


class TestSystemAPI:
    def test_liveness_is_public_and_does_not_check_redis(
        self, auth_required_client: TestClient[PodcastApp], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def fail_redis_check() -> None:
            raise RuntimeError("Redis is unavailable")

        monkeypatch.setattr("src.modules.api.misc.check_redis_connection", fail_redis_check)

        response = auth_required_client.get("/api/system/live/", follow_redirects=False)

        assert response.status_code == 200, response.text
        assert response.json() == {"status": "OK"}

    def test_old_healthz_route_is_removed(
        self, auth_required_client: TestClient[PodcastApp]
    ) -> None:
        response = auth_required_client.get("/healthz", follow_redirects=False)
        assert response.status_code == 404

    @pytest.mark.parametrize("provided", [None, "wrong", ""])
    def test_dependency_health_requires_monitoring_secret(
        self, auth_required_client: TestClient[PodcastApp], provided: str | None
    ) -> None:
        auth_required_client.app.settings.monitoring_secret = SecretStr("monitoring-test-secret")
        headers = {"X-Monitoring-Secret": provided} if provided is not None else {}
        response = auth_required_client.get("/api/system/health/", headers=headers)
        assert response.status_code == 401

    @pytest.mark.parametrize(
        "redis_ok,postgres_ok", [(True, True), (False, True), (True, False), (False, False)]
    )
    def test_dependency_health_reports_each_component(
        self,
        auth_required_client: TestClient[PodcastApp],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        redis_ok: bool,
        postgres_ok: bool,
    ) -> None:
        auth_required_client.app.settings.monitoring_secret = SecretStr("monitoring-test-secret")

        async def redis_probe() -> None:
            if not redis_ok:
                raise RuntimeError("redis test failure")

        async def postgres_probe() -> None:
            if not postgres_ok:
                raise RuntimeError("postgres test failure")

        monkeypatch.setattr("src.modules.api.misc.check_redis_connection", redis_probe)
        monkeypatch.setattr("src.modules.api.misc.check_database", postgres_probe)
        response = auth_required_client.get(
            "/api/system/health/", headers={"X-Monitoring-Secret": "monitoring-test-secret"}
        )
        assert response.status_code == (200 if redis_ok and postgres_ok else 503), response.text
        data = response.json()
        assert data["status"] == ("ok" if redis_ok and postgres_ok else "error")
        assert data["checks"] == {
            "redis": "ok" if redis_ok else "error",
            "postgres": "ok" if postgres_ok else "error",
        }
        assert data["timestamp"]
        assert ("Health check failed for redis" in caplog.text) is not redis_ok
        assert ("Health check failed for postgres" in caplog.text) is not postgres_ok

    def test_dependency_health_is_closed_without_a_configured_secret(
        self, auth_required_client: TestClient[PodcastApp]
    ) -> None:
        auth_required_client.app.settings.monitoring_secret = None
        response = auth_required_client.get(
            "/api/system/health/", headers={"X-Monitoring-Secret": "anything"}
        )
        assert response.status_code == 401
