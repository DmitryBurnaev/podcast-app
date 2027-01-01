"""The worker process keeps the container's local heartbeat fresh."""

import os
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import create_autospec

import pytest
from redis import Redis

from src.worker import ContainerWorker


class TestWorkerHeartbeatFile:
    @pytest.mark.parametrize("from_worker_process", [True, False])
    def test_only_the_worker_process_refreshes_the_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, from_worker_process: bool
    ) -> None:
        connection = Redis()
        monkeypatch.setattr(connection, "hset", create_autospec(connection.hset))
        monkeypatch.setattr(connection, "expire", create_autospec(connection.expire))
        worker = ContainerWorker(["podcast"], connection=connection, prepare_for_work=False)
        worker.pid = os.getpid() if from_worker_process else 0
        worker.heartbeat_file = tmp_path / "heartbeat"
        worker.heartbeat_file.touch()
        old_mtime = datetime.now(UTC).timestamp() - 600
        os.utime(worker.heartbeat_file, (old_mtime, old_mtime))
        initial_mtime = worker.heartbeat_file.stat().st_mtime

        worker.heartbeat()

        assert (worker.heartbeat_file.stat().st_mtime > initial_mtime) == from_worker_process
