from datetime import UTC, datetime
from uuid import uuid4

import pytest
from adapter.db.event_repository import DjangoEventRepository
from adapter.events.consumer import EventConsumer
from application.events.model import EventInput
from django.conf import settings as django_settings
from django.test import Client
from sextans.common import InternalToken
from sextans.contracts import SSEEvent
from testsupport.rbac_fixtures import tenants, users


@pytest.mark.django_db(databases=["default", "session"])
class TestGoalSafety:
    @pytest.fixture(autouse=True)
    def start_goal(self):
        self.client = Client()
        self.owner = users.create(tenant=tenants.create())
        users.login(self.client, self.owner)
        task = self.client.post("/api/sessions", {}, content_type="application/json").json()
        self.task = task["session"]["id"]
        self.url = f"/api/sessions/{self.task}/goals"
        self.goal = self.client.post(
            self.url,
            {"objective": "寻找候选", "request_id": str(uuid4())},
            content_type="application/json",
        ).json()["goal"]
        self.events = DjangoEventRepository()

    def wake(self):
        self.events.receive(
            EventInput(
                research_task_id=self.task,
                actor_kind="user",
                actor_id=str(self.owner.id),
                type="goal.started",
                correlation_id=self.goal["id"],
                payload={"goal_id": self.goal["id"]},
            )
        )

    def start(self):
        self.run = str(uuid4())
        request = self.events.dispatch(self.task, self.run).request
        assert request and self.events.deliver_pending_run(self.run, lambda _: None)
        return request

    def finish(self):
        event = SSEEvent(
            id=str(uuid4()),
            session_id=self.task,
            type="session.status",
            created_at=datetime.now(UTC),
            data={"tenant_id": str(self.owner.tenant_id), "run_id": self.run, "status": "idle"},
        )
        for _ in range(2):
            EventConsumer().handle_event(event)
        return self.client.get(self.url).json()["goals"][0]

    def test_warn_then_pause_unbudgeted_goal_and_resume(self):
        for turn in range(1, 6):
            if turn > 1:
                self.wake()
            request = self.start()
            if turn == 4:
                assert "调整策略" in request.goal["notice"]
            saved = self.finish()
            if turn < 3:
                assert not saved.get("notice")
            if turn == 3:
                assert "调整策略" in saved["notice"]
            if turn < 5:
                assert saved["status"] == "running"
        assert saved["status"] == "paused"
        assert "连续 5 轮" in saved["notice"]
        resumed = self.client.post(f"{self.url}/{saved['id']}/resume").json()["goal"]
        assert not resumed.get("notice")
        self.start()
        assert self.finish()["status"] == "running"

    def query(self, result, query="candidate"):
        call = str(uuid4())
        for kind, fields in [
            ("started", {"mcp_server": "search", "input": {"q": query}}),
            ("completed", {"status": "success", "output": {"hits": result, "request_id": call}}),
        ]:
            EventConsumer().handle_event(
                SSEEvent(
                    id=str(uuid4()),
                    session_id=self.task,
                    type=f"tool_call.{kind}",
                    created_at=datetime.now(UTC),
                    data={
                        "tenant_id": str(self.owner.tenant_id),
                        "tool_name": "search",
                        "tool_call_id": call,
                        "review_result": "allow",
                        **fields,
                    },
                )
            )
        return call

    def test_repeated_query_counts_new_result_resets_and_question_is_neutral(self, settings):
        settings.GOAL_WARN_AFTER = 1
        settings.GOAL_PAUSE_AFTER_WARNING = 1
        self.start()
        self.query(["A"])
        assert not self.finish()["notice"]
        self.wake()
        self.start()
        self.query(["A"], " candidate ")
        assert "调整策略" in self.finish()["notice"]
        self.events.receive(
            EventInput(
                research_task_id=self.task,
                actor_kind="user",
                actor_id=str(self.owner.id),
                type="user.message.received",
                correlation_id="chat",
                payload={"content": [{"type": "text", "text": "为什么？"}]},
            )
        )
        assert self.start().message
        assert self.finish()["status"] == "running"
        self.wake()
        self.start()
        self.query(["A", "B"])
        saved = self.finish()
        assert saved["status"] == "running"
        assert not saved["notice"]

    def test_retry_delay(self, settings):
        settings.GOAL_RETRY_SECONDS = 60
        settings.GOAL_RETRY_LIMIT = 1
        self.start()
        self.fail()
        self.wake()
        assert not self.events.dispatch(self.task, "too-early").request
        assert "重试" in self.client.get(self.url).json()["goals"][0]["notice"]

    def fail(self):
        EventConsumer().handle_event(
            SSEEvent(
                id=str(uuid4()),
                session_id=self.task,
                type="error",
                created_at=datetime.now(UTC),
                data={
                    "tenant_id": str(self.owner.tenant_id),
                    "run_id": self.run,
                    "code": "TIMEOUT",
                    "message": "timeout",
                },
            )
        )
        return self.finish()

    def test_retry_exhaustion_pauses_without_budget(self, settings):
        settings.GOAL_RETRY_SECONDS = 0
        settings.GOAL_RETRY_LIMIT = 1
        self.start()
        assert self.fail()["status"] == "running"
        self.wake()
        self.start()
        saved = self.fail()
        assert saved["status"] == "paused"
        assert "耗尽 1 次重试" in saved["notice"]

    def test_only_novel_grounded_conclusions_reset_the_warning(self, settings):
        settings.GOAL_WARN_AFTER = 1
        settings.GOAL_PAUSE_AFTER_WARNING = 2
        self.start()
        call = self.query(["A"])
        self.finish()
        self.wake()
        self.start()
        assert self.report({"progress": "仍在查找"})["ok"]
        assert "调整策略" in self.finish()["notice"]
        self.wake()
        self.start()
        assert not self.report({"progress": "无效依据", "tool_call_ids": ["missing"]})["ok"]
        claim = {"progress": "只有 A 符合条件", "tool_call_ids": [call]}
        assert self.report(claim)["ok"]
        assert not self.finish()["notice"]
        self.wake()
        self.start()
        assert self.report(claim)["ok"]
        assert self.report({"progress": "仍在查找"})["ok"]
        assert "调整策略" in self.finish()["notice"]

    def report(self, args):
        token = InternalToken.issue(
            secret=django_settings.INTERNAL_JWT_SECRET,
            tenant_id=str(self.owner.tenant_id),
            user_id=str(self.owner.id),
            session_id=self.task,
            request_id=self.run,
            actor_id="main",
            actor_kind="main_assistant",
            scope="runtime:goal",
        )
        return (
            Client()
            .post(
                f"/internal/research-tasks/{self.task}/goal",
                {
                    "id": self.goal["id"],
                    "revision": 1,
                    "tool": "update_goal_progress",
                    "args": args,
                },
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )
            .json()
        )

    def test_wait_is_neutral_even_when_idle_is_replayed(self, settings):
        settings.GOAL_WARN_AFTER = 1
        self.start()
        self.events.wait_for_operations(
            self.task,
            self.run,
            EventInput(
                research_task_id=self.task,
                actor_kind="main_assistant",
                actor_id="main",
                correlation_id=self.run,
                type="main.wait_requested",
                payload={"operation_ids": ["op"]},
            ),
        )
        saved = self.finish()
        assert saved["status"] == "waiting"
        assert not saved["notice"]
        assert not self.events.dispatch(self.task, "poll").request
