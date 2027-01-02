import os.path
import logging
import asyncio
from datetime import datetime
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession
from rq import Queue
from yt_dlp.utils import YoutubeDLError

from src.modules.utils import download
from src.modules.common.exceptions import UserCancellationError, DownloadingInterrupted
from src.modules.db.models import Episode
from src.modules.db.models.podcasts import EpisodeStatus
from src.modules.db.repositories import EpisodeRepository, FileRepository, FilterT
from src.modules.common.types import SystemScope
from src.modules.db.utils import cookie_file_ctx
from src.modules.services.dashboard import invalidate_dashboard
from src.modules.services.progress_events import publish_progress_status
from src.modules.services.task_notifications import store_notification
from src.modules.services.redis import RedisClient
from src.modules.services.storage import StorageS3
from src.modules.tasks.base import TaskResultCode, RQTask
from src.modules.tasks.rss import GenerateRSSTask
from src.modules.utils import processing as processing_utils
from src.modules.utils import ffmpeg as ffmpeg_utils
from src.modules.utils.common import SOURCE_CFG_MAP, SourceConfig

log_levels = {
    TaskResultCode.SUCCESS: logging.INFO,
    TaskResultCode.SKIP: logging.INFO,
    TaskResultCode.ERROR: logging.ERROR,
    TaskResultCode.CANCEL: logging.WARNING,
}
logger = logging.getLogger(__name__)
__all__ = [
    "DownloadEpisodeTask",
    "UploadedEpisodeTask",
]


class DownloadEpisodeTask(RQTask):
    """
    Allows downloading media from the source and recreate podcast's rss (by requested episode_id)
    """

    storage: StorageS3
    tmp_audio_path: Path
    episode_repository: EpisodeRepository
    file_repository: FileRepository

    def __init__(self, db_session: AsyncSession | None = None) -> None:
        super().__init__(db_session)
        self._progress_targets: set[tuple[int, int]] = set()
        self._dashboard_owners: set[int] = set()
        self._rss_podcast_ids: set[int] = set()

    # pylint: disable=arguments-differ
    async def run(self, episode_id: int) -> TaskResultCode:
        """Prepare dependencies and run the episode download workflow."""
        self.storage = StorageS3()
        self._progress_targets = set()
        self._dashboard_owners = set()
        self._rss_podcast_ids = set()
        if self._task_context is None:
            self.task_context = self._prepare_task_context(episode_id)

        self.episode_repository = EpisodeRepository(self.db_session, scope=SystemScope.ALL)
        self.file_repository = FileRepository(self.db_session, scope=SystemScope.ALL)

        try:
            code = await self.perform_run(int(episode_id))

        except UserCancellationError as exc:
            message = "Episode downloading was interrupted by user canceling: %r"
            logger.log(log_levels[TaskResultCode.CANCEL], message, exc)
            code = TaskResultCode.CANCEL
            self._progress_targets.update(
                await self.episode_repository.update_progress_status(
                    {"id": episode_id}, status=EpisodeStatus.NEW
                )
            )

        except DownloadingInterrupted as exc:
            message = "Episode downloading was interrupted: %r"
            logger.log(log_levels[exc.code], message, exc)
            code = TaskResultCode(exc.code.value)

        except Exception as exc:
            logger.exception("Unable to prepare/publish episode: %r", exc)
            self._progress_targets.update(
                await self.episode_repository.update_progress_status(
                    {"id": episode_id}, status=EpisodeStatus.ERROR
                )
            )
            code = TaskResultCode.ERROR

        return code

    async def perform_run(self, episode_id: int) -> TaskResultCode:
        """
        Main operation for downloading, performing and uploading audio to the storage.

        :raise: DownloadingInterrupted (if downloading is broken or unnecessary)
        """
        episode = await self.episode_repository.get(episode_id)
        logger.info(
            "=== [%s] START downloading process URL: %s ===",
            episode.source_id,
            episode.watch_url,
        )

        await self._save_job_id(episode)
        await self._check_is_needed(episode)
        await self._remove_unfinished(episode)
        await self._update_episodes(episode, status=EpisodeStatus.DOWNLOADING)
        self.tmp_audio_path = await self._download_episode(episode)

        await self._process_file(episode, self.tmp_audio_path)
        remote_file_size = await self._upload_file(episode, self.tmp_audio_path)
        await self._update_episodes(
            episode,
            status=EpisodeStatus.PUBLISHED,
            published_at=episode.created_at,
        )
        await self._update_files(episode, {"size": remote_file_size, "available": True})
        processing_utils.delete_file(self.tmp_audio_path)
        await self._update_all_rss(episode.source_id)

        logger.info("=== [%s] DOWNLOADING total finished ===", episode.source_id)
        return TaskResultCode.SUCCESS

    async def _save_job_id(self, episode: Episode) -> None:
        logger.info(
            "Saving taskID by episodes' filename: %s | jobID: %s",
            episode.audio_filename,
            self.task_context.job_id,
        )
        self.task_context.save_to_redis(filename=episode.audio_filename)

    async def _check_is_needed(self, episode: Episode) -> None:
        """Finding already downloaded file for episode's audio file path"""

        if not (audio_path := episode.audio.path):
            logger.debug(
                "[%s] No audio path is stored file on the DB: %s",
                episode.source_id,
                audio_path,
            )
            return

        stored_file_size = await self.storage.get_file_size(dst_path=audio_path)
        if stored_file_size and stored_file_size == episode.audio.size:
            logger.info(
                "[%s] Episode already downloaded and file correct. Downloading will be ignored.",
                episode.source_id,
            )
            await self._update_episodes(
                episode,
                status=EpisodeStatus.PUBLISHED,
                published_at=episode.created_at,
            )
            await self._update_files(episode, {"size": stored_file_size, "available": True})
            await self._update_all_rss(episode.source_id)
            raise DownloadingInterrupted(code=TaskResultCode.SKIP)

    async def _download_episode(self, episode: Episode) -> Path:
        """Fetching info from external resource and extract audio from target source"""

        source_config: SourceConfig = SOURCE_CFG_MAP[episode.source_type]
        if not source_config.need_downloading:
            if existing_path := episode.audio.path:
                return Path(existing_path)

            raise DownloadingInterrupted(
                code=TaskResultCode.ERROR,
                message="Episode [source: UPLOAD] does not contain audio with predefined path",
            )

        if not episode.watch_url:
            raise DownloadingInterrupted(
                code=TaskResultCode.ERROR,
                message="Episode does not contain source URL for downloading",
            )

        async with cookie_file_ctx(
            self.db_session, user_id=episode.owner_id, source_type=episode.source_type
        ) as cookie:
            try:
                downloaded_path = await download.download_audio(
                    episode.watch_url,
                    filename=episode.audio_filename,
                    cookie_path=(cookie.file_path if cookie else None),
                    proxy_url=source_config.proxy_url,
                )
            except YoutubeDLError as exc:
                logger.exception(
                    "=== [%s] Downloading FAILED: Could not download track: %r. "
                    "All episodes will be moved to the ERROR state",
                    episode.source_id,
                    exc,
                )
                await self._update_episodes(episode, status=EpisodeStatus.ERROR)
                await self._update_files(episode, {"available": False})
                raise DownloadingInterrupted(code=TaskResultCode.ERROR) from exc

        logger.info("=== [%s] DOWNLOADING was done ===", episode.source_id)
        return downloaded_path

    async def _remove_unfinished(self, episode: Episode) -> None:
        """Finding unfinished downloading and remove file from the storage (S3)"""

        if not (audio_path := episode.audio.path):
            return

        if episode.status not in (Episode.Status.NEW, Episode.Status.DOWNLOADING):
            logger.warning(
                "[%s] Episode is %s but file-size seems not correct. "
                "Removing not-correct file %s and reloading it from providers.",
                episode.source_id,
                episode.status,
                audio_path,
            )
            await self.storage.delete_file(audio_path)

    @staticmethod
    async def _process_file(episode: Episode, tmp_audio_path: Path) -> None:
        """Postprocessing for downloaded audio file"""
        source_config: SourceConfig = SOURCE_CFG_MAP[episode.source_type]
        if source_config.need_postprocessing:
            logger.info("=== [%s] POST PROCESSING === ", episode.source_id)
            ffmpeg_utils.ffmpeg_preparation(src_path=tmp_audio_path)
            ffmpeg_utils.ffmpeg_set_metadata(
                src_path=tmp_audio_path,
                metadata=episode.generate_metadata(),
            )
            logger.info("=== [%s] POST PROCESSING was done === ", episode.source_id)
        else:
            logger.info("=== [%s] POST PROCESSING SKIP === ", episode.source_id)

    async def _upload_file(self, episode: Episode, tmp_audio_path: Path) -> int:
        """Uploading file to the storage (S3)"""

        logger.info("=== [%s] UPLOADING === ", episode.source_id)
        remote_path = await processing_utils.upload_episode(tmp_audio_path)
        if not remote_path:
            logger.warning("=== [%s] UPLOADING was broken === ", episode.source_id)
            await self._update_episodes(episode, status=EpisodeStatus.ERROR)
            raise DownloadingInterrupted(code=TaskResultCode.ERROR)

        result_file_size = await self.storage.get_file_size(dst_path=remote_path)
        if not result_file_size:
            await self._update_episodes(episode, status=EpisodeStatus.ERROR)
            raise DownloadingInterrupted(
                code=TaskResultCode.ERROR, message="Uploaded audio is missing or empty in storage"
            )

        await self._update_files(episode, {"path": remote_path})
        logger.info(
            "=== [%s] UPLOADING was done (%i bytes) === ",
            episode.source_id,
            result_file_size,
        )
        return result_file_size

    async def _update_all_rss(self, source_id: str) -> None:
        """Collect podcasts whose feeds need updating after the transaction commits."""

        logger.info("=== [%s] Updating rss for all podcast === ", source_id)
        affected_episodes = await self.episode_repository.all(source_id=source_id)
        podcast_ids = sorted({episode.podcast_id for episode in affected_episodes})
        logger.info("[%s] Found podcasts for rss updates: %s", source_id, podcast_ids)
        self._rss_podcast_ids.update(podcast_ids)

    async def _update_episodes(
        self, episode: Episode, *, status: EpisodeStatus, published_at: datetime | None = None
    ) -> None:
        """Updating data for episodes (filtered by source_id and source_type)"""

        filter_kwargs: dict[str, FilterT] = {
            "source_id": episode.source_id,
            "source_type": episode.source_type,
            "status__ne": Episode.Status.ARCHIVED,
        }
        logger.debug("Updating episodes to %s", status)
        self._progress_targets.update(
            await self.episode_repository.update_progress_status(
                filter_kwargs, status=status, published_at=published_at
            )
        )
        await self.uow.refresh(episode)

    async def _update_files(self, episode: Episode, update_data: dict) -> None:
        """Updating data for stored files"""

        source_url = episode.audio.source_url
        logger.debug("Files update: source_url: %s | data: %s", source_url, update_data)
        await self.file_repository.update_by_filters(
            filters={"source_url": source_url},
            value=update_data,
        )
        if "size" in update_data:
            self._dashboard_owners.update(
                await self.file_repository.audio_owner_ids_for_source(source_url)
            )

    async def after_commit(self) -> None:
        """Publish episode changes and enqueue RSS updates after commit."""
        if self._rss_podcast_ids:
            queue = Queue(
                name=self.settings.rq_queue_name,
                connection=RedisClient().sync_redis,
                default_timeout=self.settings.rq_default_timeout,
            )
            for podcast_id in sorted(self._rss_podcast_ids):
                try:
                    await asyncio.to_thread(queue.enqueue, GenerateRSSTask(), podcast_id)
                except Exception:
                    logger.exception("Unable to enqueue RSS generation for podcast %s", podcast_id)

        await invalidate_dashboard(*self._dashboard_owners)
        await publish_progress_status(self._progress_targets, self.settings.redis)

    async def _notify(self, status: str) -> None:
        await super()._notify(status)
        if self.notification is None or status == "running":
            return
        for owner_id, episode_id in self._progress_targets:
            if (
                owner_id == self.notification.owner_id
                and episode_id == self.notification.resource_id
            ):
                continue
            notification = self.notification.model_copy(
                update={
                    "id": f"{self.notification.id}-{owner_id}-{episode_id}",
                    "owner_id": owner_id,
                    "resource_id": episode_id,
                    "status": status,
                }
            )
            try:
                await store_notification(notification)
            except Exception:
                logger.exception("Unable to persist shared episode task notification")


class UploadedEpisodeTask(DownloadEpisodeTask):
    """
    Allows preparations for already uploaded episodes (such as manually uploaded episodes)
    """

    async def perform_run(self, episode_id: int) -> TaskResultCode:
        """
        Main operation for downloading, performing and uploading audio to the storage.

        :raise: DownloadingInterrupted (if downloading is broken or unnecessary)
        """
        episode: Episode = await self.episode_repository.get(episode_id)
        self._progress_targets.add((episode.owner_id, episode.id))
        logger.info(
            "=== [%s] START performing uploaded episodes: %s ===",
            episode.source_id,
            episode.audio.path,
        )
        remote_size = await self.storage.get_file_size(dst_path=episode.audio.path)
        if not remote_size or remote_size != episode.audio.size:
            await self.episode_repository.update(episode, status=EpisodeStatus.ERROR)
            raise DownloadingInterrupted(
                code=TaskResultCode.ERROR,
                message=(
                    f"Performing uploaded file failed: incorrect remote file size: {remote_size}"
                ),
            )

        if episode.status == EpisodeStatus.PUBLISHED:
            raise DownloadingInterrupted(
                code=TaskResultCode.SKIP,
                message=f"Episode #{episode_id} already published.",
            )

        remote_path = await self._copy_file(episode)
        copied_size = await self.storage.get_file_size(dst_path=remote_path)
        if copied_size != remote_size:
            await self.episode_repository.update(episode, status=EpisodeStatus.ERROR)
            raise DownloadingInterrupted(
                code=TaskResultCode.ERROR, message="Copied audio size does not match the source"
            )

        await self.episode_repository.update(
            episode,
            status=EpisodeStatus.PUBLISHED,
            published_at=episode.created_at,
        )
        await self.file_repository.update(
            episode.audio,
            path=remote_path,
            size=copied_size,
            available=True,
        )
        self._dashboard_owners.add(episode.owner_id)
        await self.uow.flush()
        await self._update_all_rss(episode.source_id)
        logger.info("=== [%s] DOWNLOADING total finished ===", episode.source_id)
        return TaskResultCode.SUCCESS

    async def _copy_file(self, episode: Episode) -> str:
        """Uploading file to the storage (S3)"""

        logger.info("=== [%s] REMOTE COPYING === ", episode.source_id)
        dst_path = os.path.join(self.settings.s3.bucket_audio_path, episode.audio_filename)
        remote_path = await processing_utils.remote_copy_episode(
            src_path=episode.audio.path,
            dst_path=dst_path,
            src_file_size=episode.audio.size,
            # task_context=self.task_context,
        )
        if not remote_path:
            logger.warning("=== [%s] REMOTE COPYING was broken === ", episode.source_id)
            await self.episode_repository.update(episode, status=EpisodeStatus.ERROR)
            raise DownloadingInterrupted(code=TaskResultCode.ERROR)

        logger.info(
            "=== [%s] REMOTE COPYING was done (%s -> %s):  === ",
            episode.source_id,
            episode.audio.path,
            remote_path,
        )
        return remote_path

    async def _delete_tmp_file(self, old_file_path: str) -> None:
        logger.debug("Removing old file %s...", old_file_path)
        await self.storage.delete_file(dst_path=old_file_path)
        logger.debug("Removing done for old file %s.", old_file_path)
