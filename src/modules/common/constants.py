import enum
from types import MappingProxyType
from typing import NamedTuple, ClassVar


class NavigationItem(NamedTuple):
    title: str
    path: str
    slug: str


class ResponseCode(str, enum.Enum):
    OK = "OK"
    INTERNAL_ERROR = "INTERNAL_ERROR"
    AUTH_FAILED = "AUTH_FAILED"
    MISSED_CREDENTIALS = "MISSED_CREDENTIALS"
    SIGNATURE_EXPIRED = "SIGNATURE_EXPIRED"
    NOT_FOUND = "NOT_FOUND"
    EXPECTED_NOT_FOUND = "EXPECTED_NOT_FOUND"
    NOT_ALLOWED = "NOT_ALLOWED"
    INVITE_ERROR = "INVITE_ERROR"
    INVALID_PARAMETERS = "INVALID_PARAMETERS"
    FORBIDDEN = "FORBIDDEN"
    COMMUNICATION_ERROR = "COMMUNICATION_ERROR"


NAVIGATION: tuple[NavigationItem, ...] = (
    NavigationItem(title="Home", path="/", slug="home"),
    NavigationItem(title="Podcasts", path="/podcasts", slug="podcasts"),
    NavigationItem(title="Episodes", path="/episodes", slug="episodes"),
    NavigationItem(title="My Profile", path="/profile", slug="profile"),
    NavigationItem(title="About", path="/about", slug="about"),
)


class StringEnumMixin:
    __enum_name__: ClassVar[str] = NotImplemented
    __members__: MappingProxyType = NotImplemented

    @classmethod
    def members(cls) -> list[str]:
        """Return enum member names as strings."""
        return [str(status) for status in cls.__members__]


class AuthSkip(enum.StrEnum):
    """Just specified enum for controllers' auth configure"""

    SKIP_AUTH_API = "SKIP_AUTH_API"
    SKIP_AUTH_WEB = "SKIP_AUTH_WEB"


class SourceType(StringEnumMixin, enum.StrEnum):
    """Episode source type enumeration"""

    __enum_name__ = "source_type"

    YOUTUBE = "YOUTUBE"
    YANDEX = "YANDEX"
    UPLOAD = "UPLOAD"


class EpisodeStatus(StringEnumMixin, enum.StrEnum):
    __enum_name__ = "episode_status"

    NEW = "NEW"
    DOWNLOADING = "DOWNLOADING"
    CANCELING = "CANCELING"
    PUBLISHED = "PUBLISHED"
    ARCHIVED = "ARCHIVED"
    ERROR = "ERROR"

    # sub-statuses for DOWNLOADING (that statuses are not written to the DB, just for progress):
    DL_PENDING = "DL_PENDING"
    DL_EPISODE_DOWNLOADING = "DL_EPISODE_DOWNLOADING"
    DL_EPISODE_POSTPROCESSING = "DL_EPISODE_POSTPROCESSING"
    DL_EPISODE_UPLOADING = "DL_EPISODE_UPLOADING"
    DL_COVER_DOWNLOADING = "DL_COVER_DOWNLOADING"
    DL_COVER_UPLOADING = "DL_COVER_UPLOADING"

    @classmethod
    def members(cls) -> list[str]:
        """Return persisted episode statuses without transient download states."""
        return [status for status in cls.__members__ if not status.startswith("DL_")]


class FileType(StringEnumMixin, enum.StrEnum):
    __enum_name__ = "media_type"

    AUDIO = "AUDIO"
    IMAGE = "IMAGE"
    RSS = "RSS"


def format_storage_size(size_mb: float) -> str:
    """Format storage size in human-readable format."""
    if size_mb >= 1024:
        return f"{size_mb / 1024:.2f} GB"
    return f"{size_mb:.2f} MB"


def format_duration(seconds: int) -> str:
    """Format duration in seconds to human-readable format (HH:MM:SS or MM:SS)."""
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    secs = seconds % 60

    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def format_file_size(bytes_size: int) -> str:
    """Format file size in bytes to human-readable format (B, KB, MB, GB)."""
    if bytes_size < 1024:
        return f"{bytes_size} B"
    elif bytes_size < 1024 * 1024:
        return f"{bytes_size / 1024:.2f} KB"
    elif bytes_size < 1024 * 1024 * 1024:
        return f"{bytes_size / (1024 * 1024):.2f} MB"
    else:
        return f"{bytes_size / (1024 * 1024 * 1024):.2f} GB"


def get_episode_status_label(status: str) -> str:
    """Get human-readable label for episode status."""
    progress_labels = {
        "CANCELING": "Canceling",
        "DL_PENDING": "Pending",
        "DL_EPISODE_DOWNLOADING": "Downloading",
        "DL_EPISODE_POSTPROCESSING": "Processing",
        "DL_EPISODE_UPLOADING": "Uploading",
        "DL_COVER_DOWNLOADING": "Getting cover",
        "DL_COVER_UPLOADING": "Uploading cover",
    }
    if str(status).upper() in progress_labels:
        return progress_labels[str(status).upper()]

    return str(status).capitalize()
