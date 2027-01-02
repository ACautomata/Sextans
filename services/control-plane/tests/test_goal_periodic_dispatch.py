from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from adapter.db.event_repository import DjangoEventRepository
from adapter.events.consumer import EventConsumer
from adapter.tasks import ControlPlaneTasks
from adapter.web import views as views_module
from application.events import clock as clock_module
from application.events.model import EventInput
from django.test import Client
from sextans.contracts import SSEEvent
from testsupport.rbac_fixtures import tenants, users


class ControlledClock:
    """A wall clock the test advances instead of sleeping through the retry delay."""

    def __init__(self, now: datetime) -> None:
        self._now = now

    def now(self) -> datetime:
        return self._now

    def timestamp(self) -> float:
        return self._now.timestamp()

    def advance(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)


class RecordingRuntimeGateway:
    """Records the main runs and teammate work the periodic dispatcher delivers."""

    def __init__(self) -> None:
        self.runs = []
        self.resumed = []
        self.teammates = []
        self.cancellations = []

    def start_run(self, request):
        self.runs.append(request)
        return request.run_id

    def resume(self, request, idempotency_key):
        self.resumed.append(request)
        return request.run_id

    def cancel(self, request):
        self.cancellations.append(request)
        return True

    def start_teammate(self, request):
        self.teammates.append(request)
        return request.run_id

    def cancel_teammate(self, request):
        self.cancellations.append(request)
        return True


@pytest.mark.django_db(databases=["default", "session"])
class TestGoalPeriodicRetry:
    """Drives the Celery beat task body with a fake runtime and a controllable clock."""

    @pytest.fixture(autouse=True)
    def setup_goal(self, settings, monkeypatch):
        settings.GOAL_RETRY_SECONDS = 60
        settings.GOAL_RETRY_LIMIT = 2
        self.runtime = RecordingRuntimeGateway()
        self.clock = ControlledClock(datetime.now(UTC))
        monkeypatch.setattr(clock_module, "CLOCK", self.clock)
        self.client = Client()
        self.owner = users.create(tenant=tenants.create())
        users.login(self.client, self.owner)
        self.task = self.client.post(
            "/api/sessions", {}, content_type="application/json"
        ).json()["session"]["id"]
        self.url = f"/api/sessions/{self.task}/goals"
        self.goal = self.client.post(
            self.url,
            {"objective": "寻找候选", "request_id": str(uuid4())},
            content_type="application/json",
        ).json()["goal"]

    def dispatch_once(self) -> int:
        # The periodic entry Celery beat schedules every second, called without a broker.
        return ControlPlaneTasks(runtime=self.runtime).dispatch_research_task_events_once()

    def fail(self, request) -> None:
        EventConsumer().handle_event(
            SSEEvent(
                id=str(uuid4()),
                session_id=self.task,
                type="error",
                created_at=datetime.now(UTC),
                data={
                    "tenant_id": str(self.owner.tenant_id),
                    "run_id": request.run_id,
                    "code": "TIMEOUT",
                    "message": "timeout",
                },
            )
        )

    def goal_state(self) -> dict:
        return self.client.get(self.url).json()["goals"][0]

    def complete(self, request) -> None:
        EventConsumer().handle_event(
            SSEEvent(
                id=str(uuid4()),
                session_id=self.task,
                type="session.status",
                created_at=datetime.now(UTC),
                data={
                    "tenant_id": str(self.owner.tenant_id),
                    "run_id": request.run_id,
                    "status": "idle",
                },
            )
        )

    def send_message(self, content: str, key: str) -> dict:
        response = self.client.post(
            f"/api/sessions/{self.task}/messages",
            {"content": content},
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY=key,
        )
        assert response.status_code == 202, response.content
        return response.json()

    def test_backoff_suppresses_retry_until_deadline_then_dispatches_without_new_input(self):
        self.dispatch_once()
        first = self.runtime.runs[-1]
        assert first.goal["id"] == self.goal["id"]
        assert first.message is None
        self.fail(first)
        saved = self.goal_state()
        assert saved["status"] == "running"
        assert "60 秒后第 1 次重试" in saved["notice"]

        self.clock.advance(59)
        self.dispatch_once()
        assert len(self.runtime.runs) == 1
        assert "60 秒后第 1 次重试" in self.goal_state()["notice"]

        self.clock.advance(2)
        self.dispatch_once()
        assert len(self.runtime.runs) == 2
        retry = self.runtime.runs[-1]
        assert retry.goal["id"] == self.goal["id"]
        assert retry.message is None
        assert retry.run_id != first.run_id

        self.complete(retry)
        saved = self.goal_state()
        assert saved["status"] == "running"
        assert "重试" not in saved["notice"]
        self.dispatch_once()
        assert len(self.runtime.runs) == 3
        assert self.runtime.runs[-1].goal["id"] == self.goal["id"]

    def test_repeated_failures_exhaust_retries_and_pause_the_goal(self):
        self.dispatch_once()
        self.fail(self.runtime.runs[-1])
        self.clock.advance(60)
        self.dispatch_once()
        assert len(self.runtime.runs) == 2
        self.fail(self.runtime.runs[-1])
        assert "120 秒后第 2 次重试" in self.goal_state()["notice"]

        self.clock.advance(120)
        self.dispatch_once()
        assert len(self.runtime.runs) == 3
        self.fail(self.runtime.runs[-1])

        saved = self.goal_state()
        assert saved["status"] == "paused"
        assert "耗尽 2 次重试" in saved["notice"]
        self.clock.advance(3600)
        self.dispatch_once()
        assert len(self.runtime.runs) == 3

    def test_user_message_during_backoff_is_answered_without_moving_the_retry_deadline(
        self, monkeypatch
    ):
        monkeypatch.setattr(views_module, "HttpAgentRuntimeGateway", lambda: self.runtime)
        self.dispatch_once()
        self.fail(self.runtime.runs[-1])

        self.send_message("先解释限制", "during-backoff")
        assert len(self.runtime.runs) == 2
        answered = self.runtime.runs[-1]
        assert answered.message.content[0].text == "先解释限制"
        assert "60 秒后第 1 次重试" in self.goal_state()["notice"]

        self.complete(answered)
        assert "60 秒后第 1 次重试" in self.goal_state()["notice"]
        self.dispatch_once()
        assert len(self.runtime.runs) == 2

        self.clock.advance(60)
        self.dispatch_once()
        assert len(self.runtime.runs) == 3
        retry = self.runtime.runs[-1]
        assert retry.goal["id"] == self.goal["id"]
        assert retry.message is None
        self.fail(retry)
        assert "120 秒后第 2 次重试" in self.goal_state()["notice"]

    def test_receipt_deferred_by_backoff_is_consumed_once_the_deadline_arrives(self):
        self.dispatch_once()
        self.fail(self.runtime.runs[-1])
        report = str(uuid4())
        DjangoEventRepository().receive(
            EventInput(
                research_task_id=UUID(self.task),
                actor_kind="teammate",
                actor_id="teammate:report",
                type="team.task.completed",
                correlation_id="report",
                event_id=f"team-task:{report}",
                payload={
                    "task": {"id": report, "title": "调查", "status": "completed"},
                    "task_id": report,
                    "operation_id": report,
                    "tool_call_id": "complete-board",
                },
            )
        )
        self.dispatch_once()
        assert len(self.runtime.runs) == 1

        self.clock.advance(60)
        self.dispatch_once()
        assert len(self.runtime.runs) == 2
        deferred = self.runtime.runs[-1]
        assert deferred.goal["id"] == self.goal["id"]
        assert deferred.message is not None
        assert "调查" in deferred.message.content[0].text
        assert "completed" in deferred.message.content[0].text
        assert self.dispatch_once() == 0
