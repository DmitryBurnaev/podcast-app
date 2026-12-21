from unittest.mock import AsyncMock, Mock, create_autospec

import pytest
from rq.job import Job

from src.modules.services import task_notifications as notifications
from src.tests.fakes import FakeRedis


class TestTaskNotifications:
    @pytest.mark.parametrize(
        ("state", "result", "expected"),
        [
            ("finished", "SUCCESS", "success"),
            ("finished", "ERROR", "error"),
            ("failed", None, "error"),
            ("canceled", None, "cancelled"),
        ],
    )
    def test_reconciles_only_the_matching_job_run(
        self, monkeypatch: pytest.MonkeyPatch, state: str, result: str | None, expected: str
    ) -> None:
        task = notifications.new_notification(1, "cover", 42, "job")
        job = create_autospec(Job, instance=True, spec_set=True)
        job.instance = Mock(notification=task)
        job.get_status.return_value = state
        job.return_value.return_value = result
        monkeypatch.setattr(notifications.Job, "fetch", Mock(return_value=job))

        assert notifications._rq_status(task) == expected
        job.instance.notification = notifications.new_notification(1, "cover", 42, "job")
        assert notifications._rq_status(task) is None

    async def test_store_and_restore_are_scoped_by_owner(
        self, mocked_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(notifications, "_rq_status", Mock(return_value=None))
        own = notifications.new_notification(1, "cover", 42, "job-1")
        foreign = notifications.new_notification(2, "rss", 7, "job-2")

        await notifications.store_notification(own)
        await notifications.store_notification(foreign)
        restored = await notifications.owner_notifications(1)

        assert [item.id for item in restored] == [own.id]
        assert mocked_redis.notifications.expirations[f"task-notifications:item:{own.id}"] == 86400
        assert mocked_redis.notifications.expirations["task-notifications:owner:1"] == 86400
        assert [channel for channel, _ in mocked_redis.published] == [
            notifications.owner_progress_channel(notifications.get_redis_settings(), 1),
            notifications.owner_progress_channel(notifications.get_redis_settings(), 2),
        ]

    async def test_restore_reconciles_a_lost_terminal_event(
        self, mocked_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        task = notifications.new_notification(1, "episode", 42, "job-1")
        await notifications.store_notification(task)
        monkeypatch.setattr(notifications, "_rq_status", Mock(return_value="error"))

        restored = await notifications.owner_notifications(1)

        assert restored[0].status == "error"
        assert (await notifications.owner_notifications(1))[0].status == "error"

    async def test_publish_failure_does_not_discard_stored_state(
        self, mocked_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        task = notifications.new_notification(1, "cover", 42, "job")
        monkeypatch.setattr(
            mocked_redis.notifications, "publish", AsyncMock(side_effect=RuntimeError)
        )
        monkeypatch.setattr(notifications, "_rq_status", Mock(return_value=None))

        await notifications.store_notification(task)

        assert [item.id for item in await notifications.owner_notifications(1)] == [task.id]
