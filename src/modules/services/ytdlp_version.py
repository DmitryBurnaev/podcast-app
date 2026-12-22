"""Runtime yt-dlp version and cached PyPI update information."""

import asyncio
import logging
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version

import httpx
from packaging.version import InvalidVersion, Version
from redis.exceptions import RedisError

from src.modules.services.redis import RedisClient

logger = logging.getLogger(__name__)
PYPI_URL = "https://pypi.org/pypi/yt-dlp/json"
CACHE_KEY = "versions:yt-dlp:pypi"
CACHE_TTL = 3600
REDIS_TIMEOUT = 0.15
PYPI_TIMEOUT = 2.0


@dataclass(frozen=True)
class YtdlpVersionInfo:
    """Installed version and any newer PyPI release."""

    installed: str
    latest: str | None = None
    update_available: bool = False


async def _latest_version() -> str | None:
    cache = RedisClient()
    try:
        cached = await asyncio.wait_for(cache.async_get(CACHE_KEY), timeout=REDIS_TIMEOUT)
        if isinstance(cached, str):
            Version(cached)
            return cached

    except RedisError, TimeoutError, ValueError:
        logger.debug("Unable to read yt-dlp version cache", exc_info=True)

    try:
        async with asyncio.timeout(PYPI_TIMEOUT):
            async with httpx.AsyncClient(timeout=PYPI_TIMEOUT) as client:
                response = await client.get(PYPI_URL)
                response.raise_for_status()
                latest = response.json()["info"]["version"]
                if not isinstance(latest, str):
                    raise ValueError("Invalid PyPI version")

                Version(latest)
    except httpx.HTTPError, TimeoutError, ValueError, KeyError, TypeError:
        logger.debug("Unable to fetch yt-dlp version from PyPI", exc_info=True)
        return None

    try:
        await asyncio.wait_for(
            cache.async_set(CACHE_KEY, latest, ttl=CACHE_TTL), timeout=REDIS_TIMEOUT
        )
    except RedisError, TimeoutError:
        logger.debug("Unable to cache yt-dlp version", exc_info=True)

    return latest


async def get_ytdlp_version_info() -> YtdlpVersionInfo:
    """Return the installed version and whether PyPI offers a newer release."""
    try:
        installed = version("yt-dlp")
    except PackageNotFoundError:
        logger.warning("yt-dlp package metadata is unavailable")
        return YtdlpVersionInfo(installed="Unknown")

    latest = await _latest_version()
    try:
        update_available = latest is not None and Version(latest) > Version(installed)
    except InvalidVersion:
        logger.warning("Unable to compare yt-dlp versions")
        update_available = False

    return YtdlpVersionInfo(installed=installed, latest=latest, update_available=update_available)
