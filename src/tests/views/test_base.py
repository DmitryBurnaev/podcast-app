from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from litestar.response import Template

from src.modules.common import constants as const
from src.modules.views import VIEW_CONTROLLERS
from src.modules.views.base import BaseViewController
from src.tests.factories import make_user


class ChildControllerForTest(BaseViewController):
    pass


class QueueTaskForTest:
    @classmethod
    def get_job_id(cls, *args: object, **kwargs: object) -> str:
        return "queue-job-id"


def _controller() -> BaseViewController:
    return BaseViewController.__new__(BaseViewController)


class TestBaseControllerContext:
    @pytest.mark.parametrize(
        ("user", "user_data", "links"),
        [
            (
                None,
                {
                    "name": None,
                    "email": None,
                    "avatar": None,
                    "is_superuser": False,
                    "is_authenticated": False,
                },
                {},
            ),
            (
                make_user(email="test@podcast.dev"),
                {
                    "name": "test",
                    "email": "test@podcast.dev",
                    "avatar": "/static/img/avatar.png",
                    "is_superuser": False,
                    "is_authenticated": True,
                },
                {"admin_files": "/admin/file/list?sort_by=size&sort=desc&owner_id=1"},
            ),
            (
                make_user(id=42, email="admin@podcast.dev", is_superuser=True),
                {
                    "name": "admin",
                    "email": "admin@podcast.dev",
                    "avatar": "/static/img/avatar.png",
                    "is_superuser": True,
                    "is_authenticated": True,
                },
                {"admin_files": "/admin/file/list?sort_by=size&sort=desc&owner_id=42"},
            ),
        ],
    )
    def test_get_base_context__ok(
        self,
        monkeypatch: pytest.MonkeyPatch,
        user: object | None,
        user_data: dict[str, str | bool | None],
        links: dict[str, str],
    ) -> None:
        request = type("Request", (), {"scope": {"user": user}})()
        monkeypatch.setattr(
            "src.modules.views.base.get_app_settings",
            lambda: SimpleNamespace(
                default_user_avatar="avatar.png", admin=SimpleNamespace(base_url="/admin")
            ),
        )

        result = BaseViewController.get_base_context(request)

        assert result == {
            "current": "home",
            "navigation": const.NAVIGATION,
            "user": user_data,
            "links": links,
            "get_episode_status_label": const.get_episode_status_label,
            "format_duration": const.format_duration,
            "format_file_size": const.format_file_size,
        }

    @pytest.mark.parametrize(
        ("template_name", "expected_template_name"),
        [("page.html", "page.html"), ("", "base.html")],
    )
    def test_get_response_template__merges_base_and_page_context(
        self,
        template_name: str,
        expected_template_name: str,
    ) -> None:
        request = SimpleNamespace()
        controller = _controller()
        controller.get_base_context = Mock(
            return_value={
                "current": "home",
                "shared": "base",
            }
        )

        result = controller.get_response_template(
            template_name=template_name,
            context={
                "current": "page",
                "specific": "context",
            },
            request=request,
        )

        assert isinstance(result, Template)
        assert result.template_name == expected_template_name
        assert result.context == {
            "current": "page",
            "shared": "base",
            "specific": "context",
        }
        controller.get_base_context.assert_called_once_with(request)


class TestBaseControllerHelpers:
    def test_view_controllers__is_explicit_and_does_not_include_test_subclasses(self) -> None:
        assert VIEW_CONTROLLERS
        assert ChildControllerForTest not in VIEW_CONTROLLERS
        assert all(issubclass(controller, BaseViewController) for controller in VIEW_CONTROLLERS)

    async def test_run_task__enqueues_task_with_job_id(self) -> None:
        enqueue = Mock(return_value=None)
        app = SimpleNamespace(rq_queue=SimpleNamespace(enqueue=enqueue))

        await BaseViewController._run_task(app, QueueTaskForTest, 10, force=True)

        enqueue.assert_called_once()
        task, episode_id = enqueue.call_args.args
        assert isinstance(task, QueueTaskForTest)
        assert episode_id == 10
        assert enqueue.call_args.kwargs == {
            "force": True,
            "job_id": "queue-job-id",
        }
