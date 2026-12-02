import pytest
from litestar.testing import TestClient

from src.main import PodcastApp


class TestSystemAPI:
    def test_liveness_is_public_and_does_not_check_redis(
        self, auth_required_client: TestClient[PodcastApp], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def fail_redis_check() -> None:
            raise RuntimeError("Redis is unavailable")

        monkeypatch.setattr("src.modules.api.misc.check_redis_connection", fail_redis_check)

        response = auth_required_client.get("/healthz", follow_redirects=False)

        assert response.status_code == 200, response.text
        assert response.json() == {"status": "OK"}
