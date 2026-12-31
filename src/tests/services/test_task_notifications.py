from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock, create_autospec

import pytest
from rq.job import Job

from src.modules.schemas.notifications import OperationFeedback
from src.modules.services import task_notifications as notifications
from src.tests.fakes import FakeRedis


class TestTaskNotifications:
    async def test_retention_uses_last_update_without_extending_popup_replay(
        self, mocked_redis: FakeRedis, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clock = Mock(spec=datetime)
        start = datetime.now(UTC)
        clock.now.return_value = start
        monkeypatch.setattr(notifications, "datetime", clock)
        task = notifications.new_notification(1, "cover", 42, "job")
        await notifications.store_notification(task)
        await notifications.store_feedback(1, OperationFeedback(message="Copied", level="success"))
        clock.now.return_value = start + timedelta(hours=2)
        task.status = "success"
        await notifications.store_notification(task)
        clock.now.return_value = start + timedelta(days=7, hours=1)
        assert not await notifications.owner_notifications(1)
        assert await notifications.stored_notifications(1) == [task]
        assert await notifications.unread_ids(1) == {task.id}
        clock.now.return_value = start + timedelta(days=7, hours=3)
        assert not await notifications.stored_notifications(1)
        assert not await notifications.unread_ids(1)

    @pytest.mark.parametrize("terminal", ["success", "error", "cancelled"])
    async def test_only_terminal_status_enters_history_and_unread_count(
        self, mocked_redis: FakeRedis, terminal: str
    ) -> None:
        task = notifications.new_notification(1, "cover", 42, "job")
        await notifications.store_notification(task)
        assert await notifications.stored_notifications(1, tasks_only=True) == [task]
        assert not await notifications.stored_notifications(1)
        assert await notifications.unread_count(1) == 0
        task.status = "running"
        await notifications.store_notification(task)
        assert await notifications.stored_notifications(1, tasks_only=True) == [task]
        assert not await notifications.stored_notifications(1)
        assert not await notifications.unread_ids(1)
        await notifications.store_notification(task.model_copy(update={"status": terminal}))
        await notifications.mark_read(1, task.updated_at)
        assert await notifications.unread_ids(1) == {task.id}
        assert [item.id for item in await notifications.stored_notifications(1)] == [task.id]
        assert await notifications.unread_count(1) == 1

    async def test_pending_browser_feedback_is_transient(self, mocked_redis: FakeRedis) -> None:
        await notifications.store_feedback(1, OperationFeedback(message="Saving", level="pending"))
        assert not await notifications.stored_notifications(1)
        assert await notifications.unread_count(1) == 0

    async def test_clear_is_scoped_and_leaves_job_tracking_intact(
        self, mocked_redis: FakeRedis
    ) -> None:
        task = notifications.new_notification(1, "rss", 42, "job")
        await notifications.store_notification(task)
        mocked_redis.set("task-notifications:rss:1:42", "job")
        for owner in (1, 2):
            await notifications.store_feedback(
                owner, OperationFeedback(message="Copied", level="success")
            )
        await notifications.clear_notifications(1)
        assert not await notifications.stored_notifications(1)
        assert not await notifications.unread_ids(1)
        assert len(await notifications.stored_notifications(2)) == 1
        assert len(await notifications.unread_ids(2)) == 1
        assert len(mocked_redis.notifications.items) == 1
        assert mocked_redis.get("task-notifications:rss:1:42") == "job"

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
        assert mocked_redis.notifications.expirations[f"task-notifications:item:{own.id}"] == 604800
        assert mocked_redis.notifications.expirations["task-notifications:owner:1"] == 604800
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
