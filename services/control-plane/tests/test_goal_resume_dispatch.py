from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from adapter.db.event_repository import DjangoEventRepository
from adapter.events.consumer import EventConsumer
from adapter.tasks import ControlPlaneTasks
from adapter.web import views as views_module
from application import clock as clock_module
from application.events.model import EventInput
from django.test import Client
from sextans.contracts import SSEEvent
from testsupport.rbac_fixtures import tenants, users
from testsupport.runtime_fixtures import ControlledClock, RecordingRuntimeGateway


@pytest.mark.django_db(databases=["default", "session"])
class TestGoalResumeDispatch:
    """Drives the workbench HTTP API plus the periodic dispatcher with a fake runtime."""

    @pytest.fixture(autouse=True)
    def setup_goal(self, settings, monkeypatch):
        settings.GOAL_RETRY_SECONDS = 60
        settings.GOAL_RETRY_LIMIT = 2
        self.runtime = RecordingRuntimeGateway()
        self.clock = ControlledClock(datetime.now(UTC))
        monkeypatch.setattr(clock_module, "CLOCK", self.clock)
        monkeypatch.setattr(views_module, "HttpAgentRuntimeGateway", lambda: self.runtime)
        monkeypatch.setattr("adapter.tasks.HttpAgentRuntimeGateway", lambda: self.runtime)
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
        self.control = f"{self.url}/{self.goal['id']}"

    def dispatch_once(self) -> int:
        # The periodic entry Celery beat schedules every second, called without a broker.
        return ControlPlaneTasks().dispatch_research_task_events_once()

    def goal_state(self) -> dict:
        return self.client.get(self.url).json()["goals"][0]

    def pause(self) -> None:
        assert self.client.post(f"{self.control}/pause").json()["goal"]["status"] == "paused"

    def resume(self):
        return self.client.post(f"{self.control}/resume")

    def confirm(self, interrupt_id: str = "gate", key: str = "decision"):
        return self.client.post(
            f"/api/sessions/{self.task}/interrupts/{interrupt_id}/resume",
            {"action": "confirm"},
            content_type="application/json",
            HTTP_IDEMPOTENCY_KEY=key,
        )

    def request_confirmation(self, run_id: str, interrupt_id: str = "gate") -> None:
        consumer = EventConsumer()
        consumer.handle_event(
            SSEEvent(
                id=str(uuid4()),
                session_id=self.task,
                type="session.status",
                created_at=datetime.now(UTC),
                data={
                    "tenant_id": str(self.owner.tenant_id),
                    "run_id": run_id,
                    "status": "interrupted",
                },
            )
        )
        consumer.handle_event(
            SSEEvent(
                id=str(uuid4()),
                session_id=self.task,
                type="interrupt.requested",
                created_at=datetime.now(UTC),
                data={
                    "tenant_id": str(self.owner.tenant_id),
                    "run_id": run_id,
                    "interrupt_id": interrupt_id,
                    "reviews": [
                        {
                            "tool_call_id": "call-1",
                            "tool_name": "search_compounds",
                            "mcp_server": "compound",
                            "input": {"query": "成膜添加剂"},
                            "reason": "批量检索需您确认",
                        }
                    ],
                },
            )
        )

    def wait_for_operation(self, run_id: str, operation_id: str = "op") -> None:
        DjangoEventRepository().wait_for_operations(
            self.task,
            run_id,
            EventInput(
                research_task_id=self.task,
                actor_kind="mcp",
                actor_id="properties",
                type="main.wait_requested",
                correlation_id=run_id,
                payload={"operation_ids": [operation_id]},
            ),
        )

    def receive_completion(self, operation_id: str = "op", output: dict | None = None) -> None:
        DjangoEventRepository().receive(
            EventInput(
                research_task_id=self.task,
                actor_kind="mcp",
                actor_id="properties",
                correlation_id=operation_id,
                type="mcp.operation.completed",
                payload={
                    "operation_id": operation_id,
                    "tool_call_id": "call-compute",
                    "output": output if output is not None else {"result": 3},
                },
            )
        )

    def test_paused_goal_keeps_confirmation_unconsumed_and_resumes_without_new_message(self):
        self.dispatch_once()
        assert len(self.runtime.runs) == 1
        first = self.runtime.runs[-1]
        assert first.goal["id"] == self.goal["id"]
        self.request_confirmation(first.run_id)
        waiting = self.goal_state()
        assert waiting["status"] == "waiting"
        assert waiting["waiting_for"] == ["人工确认"]

        self.pause()
        confirmed = self.confirm()
        assert confirmed.status_code == 202, confirmed.content
        reserved_run_id = confirmed.json()["run_id"]
        # The approval stays unconsumed: no resume run and no goal progress before resume.
        self.dispatch_once()
        self.dispatch_once()
        assert len(self.runtime.runs) == 1
        assert self.goal_state()["status"] == "paused"

        resumed = self.resume()
        assert resumed.status_code == 200
        assert resumed.json()["goal"]["status"] == "waiting"
        self.dispatch_once()
        assert len(self.runtime.runs) == 2
        wake = self.runtime.runs[-1]
        assert wake.goal["id"] == self.goal["id"]
        assert wake.resume is not None
        assert wake.resume.interrupt_id == "gate"
        assert wake.resume.response.action == "confirm"
        # The run id returned by the decision is the run that actually resumes the goal.
        assert wake.run_id == reserved_run_id
        assert self.goal_state()["status"] == "running"

        # Repeated resume clicks and repeated scans never add another run.
        assert self.resume().status_code == 200
        self.dispatch_once()
        self.dispatch_once()
        assert len(self.runtime.runs) == 2

    def test_paused_goal_consumes_computation_completion_after_resume(self):
        self.dispatch_once()
        first = self.runtime.runs[-1]
        self.wait_for_operation(first.run_id, "op")
        waiting = self.goal_state()
        assert waiting["status"] == "waiting"
        assert waiting["waiting_for"] == ["计算 op"]

        self.pause()
        self.receive_completion("op", {"result": 3})
        self.dispatch_once()
        assert len(self.runtime.runs) == 1
        assert self.goal_state()["status"] == "paused"

        resumed = self.resume()
        assert resumed.status_code == 200
        assert resumed.json()["goal"]["status"] == "waiting"
        self.dispatch_once()
        assert len(self.runtime.runs) == 2
        wake = self.runtime.runs[-1]
        assert wake.goal["id"] == self.goal["id"]
        assert [item.operation_id for item in wake.wakeups] == ["op"]
        assert [item.output for item in wake.wakeups] == [{"result": 3}]
        assert self.goal_state()["status"] == "running"
        self.dispatch_once()
        assert len(self.runtime.runs) == 2

    def test_repeated_confirmation_resume_clicks_and_scans_run_the_decision_once(self):
        self.dispatch_once()
        first = self.runtime.runs[-1]
        self.request_confirmation(first.run_id)
        self.pause()

        confirmed = self.confirm()
        assert confirmed.status_code == 202, confirmed.content
        replay = self.confirm()
        assert replay.status_code == 202, replay.content
        assert replay.json()["run_id"] == confirmed.json()["run_id"]
        for _ in range(3):
            self.dispatch_once()
        assert len(self.runtime.runs) == 1

        assert self.resume().status_code == 200
        assert self.resume().status_code == 200
        self.dispatch_once()
        self.dispatch_once()
        resumed = [run for run in self.runtime.runs if run.resume is not None]
        assert len(resumed) == 1
        assert resumed[0].resume.interrupt_id == "gate"
        assert resumed[0].resume.response.action == "confirm"
        assert resumed[0].run_id == confirmed.json()["run_id"]
        assert self.goal_state()["status"] == "running"

        # Replaying the decision after it was delivered does not execute it again.
        assert self.confirm().status_code == 202
        self.dispatch_once()
        assert len(self.runtime.runs) == 2

    def test_resume_does_not_bypass_an_undecided_confirmation(self):
        self.dispatch_once()
        first = self.runtime.runs[-1]
        self.request_confirmation(first.run_id)
        self.pause()

        assert self.resume().json()["goal"]["status"] == "waiting"
        self.dispatch_once()
        assert len(self.runtime.runs) == 1

        confirmed = self.confirm()
        assert confirmed.status_code == 202, confirmed.content
        assert len(self.runtime.runs) == 2
        wake = self.runtime.runs[-1]
        assert wake.resume is not None
        assert wake.resume.interrupt_id == "gate"
        assert wake.run_id == confirmed.json()["run_id"]
        assert self.goal_state()["status"] == "running"
        self.dispatch_once()
        assert len(self.runtime.runs) == 2
