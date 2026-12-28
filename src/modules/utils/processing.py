import asyncio
import dataclasses
import json
import os
import shutil
import signal
import subprocess
import time
import logging
from pathlib import Path
from typing import Iterable, Optional, TypedDict, NamedTuple
from functools import partial, lru_cache

from litestar.datastructures import UploadFile
from rq.job import Job

from src.modules.common.constants import EpisodeStatus
from src.modules.common.exceptions import UserCancellationError
from src.modules.db.models import Episode
from src.modules.services.redis import RedisClient
from src.modules.services.storage import StorageS3
from src.settings.app import get_app_settings

logger = logging.getLogger(__name__)


@dataclasses.dataclass
class TaskContext:
    job_id: str
    _redis_key_pattern = "jobid_for_file__{}"

    def task_canceled(self) -> bool:
        """Return whether the backing RQ job was canceled."""
        job = Job.fetch(self.job_id, connection=RedisClient().sync_redis)
        job_status = job.get_status()
        logger.debug("Check for canceling: jobid: %s | status: %s", job.id, job_status)
        return job_status == "canceled"

    def save_to_redis(self, filename: str) -> None:
        """Persist this task context by source filename in Redis."""
        key = self._redis_key_pattern.format(filename)
        RedisClient().set(key, self.job_id)

    @classmethod
    @lru_cache
    def create_from_redis(cls, filename: str) -> Optional["TaskContext"]:
        """Restore a task context saved for a source filename."""
        key = cls._redis_key_pattern.format(filename)
        job_id = RedisClient().get(key)
        if isinstance(job_id, str) and job_id:
            return TaskContext(job_id=job_id)

        return None


def delete_file(filepath: str | Path | None) -> None:
    """Delete local file"""

    if filepath is None:
        logger.info("Skip deleting file with null path")
        return

    try:
        os.remove(filepath)
    except IOError as exc:
        logger.warning("Could not delete file %s: %r", filepath, exc)
    else:
        logger.info("File %s deleted", filepath)


def move_file(old_filepath: str | Path, new_file_path: str | Path) -> None:
    """Move local file"""

    try:
        shutil.move(old_filepath, new_file_path)
    except IOError as exc:
        logger.warning("Could not move file %s -> %s: %r", old_filepath, new_file_path, exc)
    else:
        logger.info("File %s moved", new_file_path)


def get_file_size(file_path: str | Path) -> int:
    """Simple tool for getting provided file's size"""
    try:
        return os.path.getsize(file_path)
    except FileNotFoundError:
        logger.warning("File %s not found. Return size 0", file_path)
        return 0


async def check_state(episodes: Iterable["Episode"]) -> list[dict]:
    """Allows getting info about download progress for requested episodes"""

    episodes = list(episodes)
    if not episodes:
        return []
    redis_client = RedisClient()
    filenames = {redis_client.get_key_by_filename(episode.audio_filename) for episode in episodes}
    current_states = await redis_client.async_get_many(filenames, pkey="event_key")
    result = []
    for episode in episodes:
        filename = episode.audio_filename
        event_key = redis_client.get_key_by_filename(filename)
        current_state = current_states.get(event_key)
        status, completed, current_file_size, total_file_size = progress_values(
            episode.status, current_state
        )

        result.append(
            {
                "status": status,
                "episode_id": episode.id,
                "podcast_id": episode.podcast_id,
                "completed": completed,
                "current_file_size": current_file_size,
                "total_file_size": total_file_size,
            }
        )

    return result


class CurrentState(TypedDict):
    processed_bytes: int
    total_bytes: int
    status: str


class ProgressValues(NamedTuple):
    status: str
    completed: float | int = 0
    processed: int = 0
    total: int = 0


def progress_values(
    episode_status: str,
    current_state: CurrentState | None,
) -> ProgressValues:
    """Combine the persisted lifecycle status with Redis transfer counters."""
    if episode_status not in Episode.PROGRESS_STATUSES:
        completed: float | int = 100 if episode_status == EpisodeStatus.PUBLISHED else 0
        return ProgressValues(str(episode_status), completed=completed)

    canceling = episode_status == EpisodeStatus.CANCELING
    if not current_state:
        return ProgressValues(
            status=str(EpisodeStatus.CANCELING if canceling else EpisodeStatus.DL_PENDING)
        )

    processed = max(0, current_state["processed_bytes"])
    total = max(0, current_state["total_bytes"])
    completed = min(100, round(processed / total * 100, 2)) if total else 0
    status = str(EpisodeStatus.CANCELING if canceling else current_state["status"])
    return ProgressValues(status=status, completed=completed, processed=processed, total=total)


async def reset_episode_progress(episode: Episode) -> None:
    """Replace progress left by an earlier download before queuing a new one."""
    redis_client = RedisClient()
    event_key = redis_client.get_key_by_filename(episode.audio_filename)
    await redis_client.async_set(
        event_key,
        {
            "event_key": event_key,
            "status": str(EpisodeStatus.DL_PENDING),
            "processed_bytes": 0,
            "total_bytes": 0,
        },
        ttl=get_app_settings().download_event_redis_ttl,
    )


def upload_process_hook(filename: str, chunk: int) -> None:
    """
    Allows handling uploading to S3 storage and update redis state (for user's progress).
    It is called by `s3.upload_file` (`podcast.utils.upload_episode`)
    """
    episode_process_hook(filename=filename, status=EpisodeStatus.DL_EPISODE_UPLOADING, chunk=chunk)


def post_processing_process_hook(
    filename: str,
    target_path: str,
    total_bytes: int,
    src_file_path: str | Path = "",
) -> None:
    """
    Allows handling progress for ffmpeg file's preparations
    """
    processed_bytes = 0
    while processed_bytes < total_bytes:
        processed_bytes = get_file_size(target_path)
        episode_process_hook(
            filename=filename,
            status=EpisodeStatus.DL_EPISODE_POSTPROCESSING,
            total_bytes=total_bytes,
            processed_bytes=processed_bytes,
            processing_filepath=src_file_path,
        )
        time.sleep(1)  # nosemgrep: arbitrary-sleep -- rate-limit progress polling


def episode_process_hook(
    status: EpisodeStatus,
    filename: str,
    total_bytes: int = 0,
    processed_bytes: int = 0,
    chunk: int = 0,
    processing_filepath: str | Path | None = None,
) -> None:
    """Allows handling processes of performing episode's file."""
    redis_client = RedisClient()
    filename = os.path.basename(filename)
    event_key = redis_client.get_key_by_filename(filename)
    current_event_data = redis_client.get(event_key)
    if current_event_data and isinstance(current_event_data, dict):
        total_bytes = total_bytes or current_event_data.get("total_bytes", 0)
        processed_bytes = processed_bytes or current_event_data.get("processed_bytes", 0) + chunk

    event_data: dict[str, str | int] = {
        "event_key": event_key,
        "status": str(status),
        "processed_bytes": processed_bytes,
        "total_bytes": total_bytes,
    }
    settings = get_app_settings()
    redis_client.set(event_key, event_data, ttl=settings.download_event_redis_ttl)
    redis_client.publish(
        channel=settings.redis.progress_pubsub_ch,
        message=settings.redis.progress_pubsub_signal,
    )
    task_context = TaskContext.create_from_redis(filename)
    if task_context and task_context.task_canceled():
        if status == EpisodeStatus.DL_EPISODE_POSTPROCESSING:
            logger.warning("Canceling postprocessing task for file %s...", processing_filepath)
            kill_process(grep=f"ffmpeg -y -i {processing_filepath}")
            return

        raise UserCancellationError(f"Task with jobID {task_context.job_id} marked as 'canceled'")

    if processed_bytes and total_bytes:
        progress = f"{processed_bytes / total_bytes:.2%}"
    else:
        progress = f"processed = {processed_bytes} | total = {total_bytes}"

    logger.info("[%s] for %s: %s", status, filename, progress)


async def upload_episode(src_path: Path) -> str | None:
    """Allows uploading src_path to S3 storage"""

    filename = os.path.basename(src_path)
    episode_process_hook(
        filename=filename,
        status=EpisodeStatus.DL_EPISODE_UPLOADING,
        processed_bytes=0,
        total_bytes=get_file_size(src_path),
    )
    logger.info("Upload for %s started.", filename)
    settings = get_app_settings()
    remote_path = await StorageS3().upload_file(
        src_path=str(src_path),
        dst_path=settings.s3.bucket_audio_path,
        callback=partial(upload_process_hook, filename),
    )
    if not remote_path:
        logger.warning("Couldn't upload file to S3 storage. SKIP")
        episode_process_hook(filename=filename, status=EpisodeStatus.ERROR, processed_bytes=0)
        return None

    logger.info("Great! uploading for %s was done!", filename)
    logger.debug("Finished uploading for file %s. \n Result url is %s", filename, remote_path)
    return remote_path


async def remote_copy_episode(src_path: str, dst_path: str, src_file_size: int) -> str | None:
    """Allows uploading src_path to S3 storage"""

    filename = os.path.basename(src_path)
    episode_process_hook(
        filename=filename,
        status=EpisodeStatus.DL_EPISODE_UPLOADING,
        processed_bytes=0,
        total_bytes=src_file_size,
    )
    logger.debug("Remotely copying for %s started.", filename)
    remote_path = await StorageS3().copy_file(src_path=str(src_path), dst_path=dst_path)
    if not remote_path:
        logger.warning("Couldn't move file in S3 storage remotely. SKIP")
        episode_process_hook(filename=filename, status=EpisodeStatus.ERROR, processed_bytes=0)
        return None

    logger.debug("Finished moving s3 for file %s. \n Remote path is %s", filename, remote_path)
    return remote_path


async def save_uploaded_file(
    uploaded_file: UploadFile, prefix: str, max_file_size: int, tmp_path: Path
) -> Path:
    _, file_ext = os.path.splitext(uploaded_file.filename)
    result_file_path = tmp_path / f"{prefix}{file_ext}"
    file_content = await uploaded_file.read()
    with open(result_file_path, "wb") as f:
        await asyncio.to_thread(f.write, file_content)

    file_size = get_file_size(result_file_path)
    if file_size < 1:
        raise ValueError("result file-size is less than allowed")

    if file_size > max_file_size:
        raise ValueError("result file-size is more than allowed")

    return result_file_path


async def publish_redis_stop_downloading(episode_id: int) -> None:
    settings = get_app_settings()
    await RedisClient().async_publish(
        channel=settings.redis.stop_downloading_pubsub_ch,
        message=json.dumps({"episode_id": episode_id}),
    )


def kill_process(grep: str) -> None:
    """Finds (with grep) process and tries to kill it"""

    try:
        logger.debug("KILL: Trying to kill subprocess by grep: '%s'", grep)
        process_list = subprocess.run(
            ["ps", "aux"],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception as exc:
        logger.error("KILL: Couldn't kill subprocess by grep: %s | err: %r", grep, exc)
        return

    killed_pids: list[int] = []
    current_pid = os.getpid()
    for line in process_list.stdout.splitlines():
        if grep not in line:
            continue

        columns = line.split(None, 10)
        if len(columns) < 2:
            continue

        try:
            pid = int(columns[1])
        except ValueError:
            logger.warning("KILL: Couldn't parse pid from ps line: %s", line)
            continue

        if pid == current_pid:
            continue

        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            logger.info("KILL: Process already gone for pid %s by grep: '%s'", pid, grep)
        except PermissionError as exc:
            logger.error("KILL: Couldn't kill pid %s by grep: %s | err: %r", pid, grep, exc)
        else:
            killed_pids.append(pid)

    if killed_pids:
        logger.info("KILL: Killed processes by grep: '%s' | pids: %s", grep, killed_pids)
    else:
        logger.info("KILL: No processes found by grep: '%s'", grep)
