"""Retrieve public YouTube metadata for an episode draft."""

import asyncio
import logging
from urllib.parse import urlsplit

import httpx

from src.modules.utils.common import SourceInfo, SourceMediaInfo

logger = logging.getLogger(__name__)
OEMBED_URL = "https://www.youtube.com/oembed"
OEMBED_TIMEOUT = 3.0


async def get_youtube_oembed_info(source: SourceInfo) -> SourceMediaInfo | None:
    """Return usable public metadata, or None when oEmbed is unavailable."""
    if source.url is None:
        return None

    try:
        async with asyncio.timeout(OEMBED_TIMEOUT):
            async with httpx.AsyncClient(timeout=OEMBED_TIMEOUT) as client:
                response = await client.get(
                    OEMBED_URL, params={"url": source.url, "format": "json"}
                )
                response.raise_for_status()
                payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError("Invalid oEmbed response")

        title = payload.get("title")
        if not isinstance(title, str) or not title.strip() or len(title) > 256:
            raise ValueError("Missing or invalid oEmbed title")

        author = payload.get("author_name")
        if not isinstance(author, str) or len(author) > 256:
            author = None

        thumbnail = payload.get("thumbnail_url")
        if not isinstance(thumbnail, str) or len(thumbnail) > 512:
            thumbnail = ""
        else:
            try:
                url = urlsplit(thumbnail)
                trusted_thumbnail = url.scheme == "https" and url.hostname in {
                    "i.ytimg.com",
                    "img.youtube.com",
                }
            except ValueError:
                trusted_thumbnail = False
            if not trusted_thumbnail:
                thumbnail = ""

        return SourceMediaInfo(
            watch_url=source.url,
            source_id=source.id,
            description=None,
            thumbnail_url=thumbnail,
            title=title.strip(),
            author=author,
            length=0,
            chapters=[],
        )
    except httpx.HTTPError, TimeoutError, ValueError, TypeError:
        logger.info("Unable to retrieve YouTube oEmbed metadata", exc_info=True)
        return None
