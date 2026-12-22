import pytest

from src.settings.app import AppSettings


class TestAppReleaseUrl:
    def test_unconfigured_source_has_no_release_link(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("APP_SOURCE_URL", "")

        assert AppSettings(app_version="2026.12.2").app_release_url is None

    @pytest.mark.parametrize(
        "source_url",
        ["https://github.com/owner/podcast-app", "https://github.com/owner/podcast-app/"],
    )
    def test_builds_release_link_from_environment(
        self, monkeypatch: pytest.MonkeyPatch, source_url: str
    ) -> None:
        monkeypatch.setenv("APP_SOURCE_URL", source_url)
        settings = AppSettings(app_version="2026.12.2")

        assert (
            settings.app_release_url
            == "https://github.com/owner/podcast-app/releases/tag/2026.12.2"
        )

    @pytest.mark.parametrize("version", ["", "latest"])
    def test_unknown_version_links_to_releases(self, version: str) -> None:
        settings = AppSettings(
            app_source_url="https://github.com/owner/podcast-app/", app_version=version
        )

        assert settings.app_release_url == "https://github.com/owner/podcast-app/releases"

    def test_encodes_version_in_fragment(self) -> None:
        settings = AppSettings(
            app_source_url="https://github.com/owner/podcast-app", app_version="dev/a b"
        )

        assert settings.app_release_url.endswith("/releases/tag/dev%2Fa%20b")
