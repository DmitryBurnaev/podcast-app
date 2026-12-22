"""Episode creation service: create episode from source URL (stub with random data)."""

import logging
import re
from typing import NotRequired, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from src.modules.common.constants import SourceType
from src.modules.common.exceptions import SourceFetchError, SourceMetadataUnavailableError
from src.modules.db.models import File
from src.modules.db.models.media import MediaType
from src.modules.db.models.podcasts import Episode
from src.modules.db.repositories import EpisodeRepository, FileRepository
from src.modules.common.types import OwnerScope
from src.modules.db.utils import cookie_file_ctx
from src.modules.utils import common as common_utils
from src.modules.utils.common import SourceInfo, SourceConfig, SOURCE_CFG_MAP, SourceMediaInfo
from src.modules.services.youtube_oembed import get_youtube_oembed_info
from src.settings.app import AppSettings, get_app_settings

logger = logging.getLogger(__name__)
__all__ = ("EpisodeCreator",)

DEFAULT_OWNER_ID = 1
SOURCE_ID_MAX_LENGTH = 32
WATCH_URL_MAX_LENGTH = 128


class EpisodeData(TypedDict):
    podcast_id: int
    owner_id: NotRequired[int | None]
    cookie_id: NotRequired[int | None]
    audio: NotRequired[File]
    image: NotRequired[File]
    image_id: NotRequired[int | None]
    audio_id: NotRequired[int | None]
    source_id: str
    source_type: SourceType
    watch_url: str | None
    title: str
    description: str | None
    author: str | None
    length: int
    chapters: list[dict] | None


class EpisodeCreator:
    """Allows extracting info from Source end create episode (if necessary)"""

    symbols_regex = re.compile(r"[&^<>*#]")
    http_link_regex = re.compile(r"https?://(?:[a-zA-Z]|[0-9]|[?._\-@*()%=/])+")
    podcast_id: int
    source_info: SourceInfo
    source_id: str

    def __init__(self, db_session: AsyncSession, user_id: int):
        self.db_session: AsyncSession = db_session
        self.user_id: int = user_id
        self.settings: AppSettings = get_app_settings()
        self.metadata_only = False
        self.user_scope: OwnerScope = OwnerScope(user_id)
        self.episode_repository: EpisodeRepository = EpisodeRepository(
            db_session,
            scope=self.user_scope,
        )

    async def create(self, podcast_id: int, source_url: str) -> Episode:
        """
        Allows to create new or return exists episode for current podcast

        :raise: `src.exceptions.SourceFetchError`
        :return: New <Episode> object
        """
        self.podcast_id: int = podcast_id
        self.created = False
        self.metadata_only = False
        self.source_info: SourceInfo = common_utils.extract_source_info(source_url)

        same_episodes = await self.episode_repository.all(source_id=self.source_info.id)
        episode_in_podcast, last_same_episode = None, None
        for episode in same_episodes:
            last_same_episode = last_same_episode or episode
            if episode.podcast_id == self.podcast_id:
                episode_in_podcast = episode
                break

        if episode_in_podcast:
            logger.info(
                "Episode for video [%s] already exists for current podcast %s. Retrieving %s...",
                self.source_info.id,
                self.podcast_id,
                episode_in_podcast,
            )
            return episode_in_podcast

        episode_data = await self._get_episode_data(same_episode=last_same_episode)
        audio, image = episode_data.pop("audio"), episode_data.pop("image")
        episode = await self.episode_repository.create(
            source_id=episode_data["source_id"],
            source_type=episode_data["source_type"],
            watch_url=episode_data["watch_url"],
            title=episode_data["title"],
            description=episode_data["description"],
            author=episode_data["author"],
            length=episode_data["length"],
            chapters=episode_data["chapters"],
            podcast_id=self.podcast_id,
            owner_id=self.user_id,
            image_id=episode_data.get("image_id"),
            audio_id=episode_data.get("audio_id"),
        )
        episode.audio, episode.image = audio, image
        self.created = True
        return episode

    def _replace_special_symbols(self, value):
        if self.settings.render_links:
            # skip links masking for showing links in description
            return value

        res = self.http_link_regex.sub("[LINK]", value)
        return self.symbols_regex.sub("", res)

    async def _get_episode_data(self, same_episode: Episode | None) -> EpisodeData:
        """
        Allows getting information for new episode.
        This info can be given from same episode (episode which has same source_id)
        and part information - from ExternalSource (ex.: YouTube)

        :return: dict with information for the new episode
        """

        if same_episode:
            logger.info(
                "Episode for video %s already exists: %s.", self.source_info.id, same_episode
            )
            same_episode_data = same_episode.to_dict()
        else:
            logger.info("New episode for source %s will be created.", self.source_info.id)
            same_episode_data = {}

        async with cookie_file_ctx(self.db_session, self.user_id, self.source_info.type) as cookie:
            source_config: SourceConfig = SOURCE_CFG_MAP[self.source_info.type]
            self.source_info.cookie_path = cookie.file_path if cookie else None
            self.source_info.proxy_url = source_config.proxy_url
            extract_error, source_info = await common_utils.get_source_media_info(self.source_info)

        if not source_info and not same_episode and self.source_info.type is SourceType.YOUTUBE:
            source_info = await get_youtube_oembed_info(self.source_info)
            self.metadata_only = source_info is not None

        if source_info:
            chapters = None
            if source_info.chapters:
                chapters = [chapter.as_dict for chapter in source_info.chapters]

            new_episode_data = EpisodeData(
                {
                    "podcast_id": self.podcast_id,
                    "source_id": self.source_info.id,
                    "source_type": self.source_info.type,
                    "watch_url": source_info.watch_url,
                    "title": self._replace_special_symbols(source_info.title),
                    "description": (
                        self._replace_special_symbols(source_info.description)
                        if source_info.description is not None
                        else None
                    ),
                    "author": source_info.author,
                    "length": source_info.length,
                    "chapters": chapters,
                }
            )

        elif same_episode:
            same_episode_data.pop("id", None)
            new_episode_data = EpisodeData(
                source_id=same_episode.source_id,
                source_type=same_episode.source_type,
                watch_url=same_episode.watch_url,
                title=same_episode.title,
                description=same_episode.description,
                author=same_episode.author,
                length=same_episode.length,
                chapters=same_episode.chapters,
                image_id=same_episode.image_id,
                audio_id=same_episode.audio_id,
                cookie_id=same_episode.cookie_id,
                image=same_episode.image,
                audio=same_episode.audio,
                podcast_id=self.podcast_id,
            )

        else:
            if self.source_info.type is SourceType.YOUTUBE and re.search(
                r"\bconfirm (?:that )?you['’]re not a bot\b", extract_error or "", re.IGNORECASE
            ):
                raise SourceMetadataUnavailableError(
                    message="YouTube asked the server to verify it is not a bot. "
                    "The episode was not added."
                )

            raise SourceMetadataUnavailableError()

        audio_file, image_file = await self._create_files(same_episode, source_info)
        new_episode_data.update(
            {
                "podcast_id": self.podcast_id,
                "owner_id": self.user_id,
                "cookie_id": cookie.id if cookie else None,
                "image_id": image_file.id,
                "audio_id": audio_file.id,
                "image": image_file,
                "audio": audio_file,
            }
        )
        return new_episode_data

    async def _create_files(
        self,
        same_episode: Episode | None,
        source_info: SourceMediaInfo | None,
    ) -> tuple[File, File]:
        file_repository = FileRepository(self.db_session, scope=self.user_scope)
        if same_episode is not None:
            if same_episode.image_id is None or same_episode.audio_id is None:
                raise RuntimeError("Unable to create copy of episode: missing image/audio in copy")

            image_file = await file_repository.copy(
                file_id=same_episode.image_id,
            )
            audio_file = await file_repository.copy(
                file_id=same_episode.audio_id,
                available=False,
            )

        elif source_info:
            image_file = await file_repository.create(
                type=MediaType.IMAGE,
                public=True,
                available=False,
                owner_id=self.user_id,
                source_url=source_info.thumbnail_url,
                access_token=File.generate_token(),
            )
            audio_file = await file_repository.create(
                type=MediaType.AUDIO,
                available=False,
                owner_id=self.user_id,
                source_url=source_info.watch_url,
                access_token=File.generate_token(),
            )

        else:
            raise SourceFetchError(
                f"Creating new files failed: same_episode or source_info required | source_id: "
                f"{self.source_info.id}"
            )

        return audio_file, image_file
