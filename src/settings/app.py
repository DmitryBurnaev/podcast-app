import logging
import tempfile
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

from pydantic import SecretStr, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from src.settings import APP_DIR, ROOT_DIR
from src.settings.db import DBSettings, RedisSettings, S3Settings
from src.settings.utils import prepare_settings
from src.settings.log import LogSettings

__all__ = (
    "get_app_settings",
    "AppSettings",
    "AuthSettings",
    "SMTPSettings",
)

logger = logging.getLogger(__name__)


class FlagsSettings(BaseSettings):
    """Implements settings which are loaded from environment variables"""

    model_config = SettingsConfigDict(env_prefix="FLAG_", extra="ignore")

    debug_mode: bool = False
    api_debug_mode: bool = False
    send_invites: bool = False


class AdminSettings(BaseSettings):
    """Implements settings which are loaded from environment variables"""

    model_config = SettingsConfigDict(env_prefix="ADMIN_")

    username: str = Field(default_factory=lambda: "admin", description="Default admin username")
    password: SecretStr = Field(
        default_factory=lambda: SecretStr("podcast-admin!"),
        description="Default admin password",
    )
    session_expiration_time: int = 2 * 24 * 3600
    base_url: str = "/padm"
    title: str = "Podcast Admin"


class AuthSettings(BaseSettings):
    """Browser session cookie and UserSession TTL (env prefix AUTH_)."""

    model_config = SettingsConfigDict(env_prefix="AUTH_")

    session_cookie_name: str = "podcast_session_id"
    session_ttl_seconds: int = Field(
        default=30 * 24 * 3600,
        description="UserSession lifetime and cookie max-age in seconds",
    )
    cookie_secure: bool | None = Field(
        default=None,
        description="Set-Cookie Secure flag; None means not debug -> True, debug -> False",
    )


class SMTPSettings(BaseSettings):
    """SMTP settings which are loaded from environment variables"""

    model_config = SettingsConfigDict(env_prefix="SMTP_")

    host: str | None = None
    port: int = 465
    username: str | None = None
    password: SecretStr | None = None
    starttls: bool | None = None
    use_tls: bool = True
    from_email: str = ""


class AppSettings(BaseSettings):
    """Application settings which are loaded from environment variables"""

    model_config = SettingsConfigDict(env_file=ROOT_DIR / ".env", extra="ignore")

    # core app settings
    app_secret_key: SecretStr = Field(
        default_factory=lambda: SecretStr("podcast-app-secret!"),
        description="Application secret key",
    )
    app_host: str = "0.0.0.0"
    app_port: int = 8000
    app_version: str = "latest"
    app_source_url: str = Field(
        default="",
        description="Source repository URL used for release links (env: APP_SOURCE_URL)",
    )
    app_hot_reload: bool = False
    monitoring_secret: SecretStr | None = Field(
        default=None, description="Secret for the dependency health endpoint"
    )
    app_dir: Path = APP_DIR

    # nested settings:
    flags: FlagsSettings = Field(default_factory=FlagsSettings)
    log: LogSettings = Field(default_factory=LogSettings)
    auth: AuthSettings = Field(default_factory=AuthSettings)
    smtp: SMTPSettings = Field(default_factory=SMTPSettings)
    db: DBSettings = Field(default_factory=DBSettings)
    redis: RedisSettings = Field(default_factory=RedisSettings)
    s3: S3Settings = Field(default_factory=S3Settings)
    admin: AdminSettings = Field(default_factory=AdminSettings)

    # other settings
    api_docs_enabled: bool = False
    admin_base_url: str = "/padm"
    admin_title: str = "Podcast App Admin"
    admin_session_expiration_time: int = Field(
        default=8 * 3600,
        description="SQLAdmin session lifetime in seconds",
    )
    jwt_algorithm: str = "HS512"
    jwt_expires_in: int = Field(default=5 * 60, description="JWT token expiration time in seconds")
    jwt_refresh_expires_in: int = Field(
        default=30 * 24 * 3600, description="JWT refresh token expiration time in seconds"
    )
    http_proxy_url: str | None = Field(default_factory=lambda: None, description="Socks5 Proxy URL")
    render_links: bool = True
    episode_chapters_title_length: int = 65
    sentry_dsn: str | None = None
    sens_data_encrypt_key: str | None = None
    site_url: str = "https://podcast.site.com"
    service_url: str = "https://podcast-service.site.com/"
    default_request_user_ip: str = "127.0.0.1"
    request_ip_header: str = "X-Real-IP"
    default_pagination_limit: int = 20
    default_limit_list_api: int = 20
    filename_salt: str = "HH78NyP4EXsGy99"
    email_from: str = Field(default="", description="Default email from address")
    invite_link_expires_in: int = Field(
        default=3 * 24 * 3600,
        description="Invite link expiration time in seconds",
    )
    reset_password_link_expires_in: int = Field(
        default=3 * 3600,
        description="Reset password link expiration time in seconds",
    )
    download_event_redis_ttl: int = Field(
        default=60 * 60,
        description="Download event Redis TTL in seconds",
    )
    rq_queue_name: str = "podcast"
    rq_heartbeat_file: Path | None = Field(default=None, description="Local RQ heartbeat file")
    rq_default_timeout: int = Field(default=24 * 3600, description="RQ default timeout in seconds")
    ffmpeg_timeout: int = Field(default=2 * 60 * 60, description="FFmpeg timeout in seconds")
    max_upload_attempt: int = 5
    max_upload_audio_filesize: int = Field(
        default=1024 * 1024 * 512,
        description="Max upload audio filesize in bytes",
    )
    max_upload_image_filesize: int = Field(
        default=1024 * 1024 * 10,
        description="Max upload image filesize in bytes",
    )
    retry_upload_timeout: int = 1
    default_episode_cover: str = "episode-default.jpg"
    default_podcast_cover: str = "podcast-default.jpg"
    media_cache_dir: Path = Field(
        default_factory=lambda: ROOT_DIR / ".local" / "media_cache" / "episodes_cover",
        description="Local directory for cached podcast and episode covers (env: MEDIA_CACHE_DIR)",
    )
    auth_password_hash_algorithm: str = "pbkdf2_sha256"
    auth_password_hash_iterations: int = 180000
    auth_cookie_secure: bool = True
    ui_timezone: ZoneInfo | None = Field(
        default=None,
        description="UI timezone (from env UT_TIMEZONE, e.g. 'Europe/Moscow')",
    )
    default_user_avatar: str = "podcast-default.jpg"

    @field_validator("ui_timezone", mode="before")
    @classmethod
    def validate_timezone(cls, v: str | None) -> ZoneInfo | None:
        """Convert timezone string to ZoneInfo object"""
        if v is None or v == "":
            return None

        try:
            return ZoneInfo(v)
        except Exception as exc:
            logger.error("AppSettings: unable to convert timezone to ZoneInfo: %s", exc)
            return None

    @field_validator("media_cache_dir", mode="before")
    @classmethod
    def coerce_episode_cover_cache_dir_to_path(cls, v: Path | str | None) -> Path | None:
        """Coerce env string to Path so MEDIA_CACHE_DIR works."""
        if v is None or isinstance(v, Path):
            return v

        return Path(v)

    def auth_cookie_secure_effective(self) -> bool:
        """Secure cookie: explicit AUTH_COOKIE_SECURE or off in debug for local HTTP."""
        if self.auth.cookie_secure is not None:
            return self.auth.cookie_secure
        return not self.flags.debug_mode

    @property
    def app_release_url(self) -> str | None:
        """Return the configured repository's release link, if configured."""
        if not self.app_source_url:
            return None

        releases_url = f"{self.app_source_url.rstrip('/')}/releases"
        if not self.app_version or self.app_version == "latest":
            return releases_url

        return f"{releases_url}/tag/{quote(self.app_version, safe='')}"

    @property
    def template_path(self) -> Path:
        """Path to templates directory"""
        return APP_DIR / "templates"

    @property
    def tmp_path(self) -> Path:
        """Temporary directory path"""
        return Path(tempfile.mkdtemp(prefix="podcast__"))

    @property
    def tmp_audio_path(self) -> Path:
        """Temporary audio directory path"""
        return Path(tempfile.mkdtemp(prefix="podcast_audio__"))

    @property
    def tmp_rss_path(self) -> Path:
        """Temporary RSS directory path"""
        return Path(tempfile.mkdtemp(prefix="podcast_rss__"))

    @property
    def tmp_image_path(self) -> Path:
        """Temporary image directory path"""
        return Path(tempfile.mkdtemp(prefix="podcast_images__"))

    @property
    def tmp_cookies_path(self) -> Path:
        """Temporary cookies directory path"""
        return Path(tempfile.mkdtemp(prefix="podcast_cookies__"))

    @property
    def tmp_meta_path(self) -> Path:
        """Temporary metadata directory path"""
        return Path(tempfile.mkdtemp(prefix="podcast_meta__"))


@lru_cache
def get_app_settings() -> AppSettings:
    """Prepares application settings from environment variables"""
    return prepare_settings(AppSettings)
