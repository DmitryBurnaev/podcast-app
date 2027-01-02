"""Shared handling of uploaded source cookie files."""

from litestar.datastructures import UploadFile

from src.modules.common.constants import SourceType
from src.modules.common.exceptions import InvalidParametersAPIError
from src.modules.db.models.podcasts import Cookie


async def parse_cookie_form(data: dict[str, object]) -> tuple[SourceType, str]:
    """Validate an uploaded cookie file and return its source and encrypted content."""
    source_type_raw = data.get("source_type", "")
    if not source_type_raw:
        raise InvalidParametersAPIError(details={"source_type": "Source type is required."})

    try:
        source_type = SourceType(str(source_type_raw).upper())
    except ValueError as exc:
        raise InvalidParametersAPIError(
            details={"source_type": "Unsupported source type."}
        ) from exc

    uploaded_file = data.get("file") or next(
        (value for value in data.values() if isinstance(value, UploadFile)), None
    )
    if not isinstance(uploaded_file, UploadFile):
        raise InvalidParametersAPIError(details={"file": "Cookie file is required."})

    try:
        file_content = (await uploaded_file.read()).decode()
    except UnicodeDecodeError as exc:
        raise InvalidParametersAPIError(details={"file": str(exc)}) from exc

    return source_type, Cookie.get_encrypted_data(file_content)
