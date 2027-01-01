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
        self.start()
        assert self.report({"progress": "仍在查找"})["ok"]
        assert "调整策略" in self.finish()["notice"]
        self.start()
        assert not self.report({"progress": "无效依据", "tool_call_ids": ["missing"]})["ok"]
        claim = {"progress": "只有 A 符合条件", "tool_call_ids": [call]}
        assert self.report(claim)["ok"]
        assert not self.finish()["notice"]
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

    def test_user_overtakes_undelivered_continuation_after_restart(self):
        self.start()
        self.finish()
        claimed = self.events.dispatch(self.task, "delayed").request
        assert claimed and not claimed.message
        restarted = DjangoEventRepository()
        restarted.receive(
            EventInput(
                research_task_id=self.task,
                actor_kind="user",
                actor_id=str(self.owner.id),
                type="user.message.received",
                correlation_id="chat",
                payload={"content": [{"type": "text", "text": "先解释限制"}]},
            )
        )
        delivered = []
        assert not restarted.deliver_pending_run("delayed", delivered.append)
        assert not delivered
        assert self.start().message.content[0].text == "先解释限制"
        assert not restarted.dispatch(self.task, "parallel").request
        self.finish()
        assert not self.start().message

    def test_question_while_waiting_preserves_the_dependency_after_idle(self):
        self.start()
        scope = {"research_task_id": self.task, "correlation_id": self.run}
        self.events.wait_for_operations(
            self.task, self.run, EventInput(
                **scope, actor_kind="main_assistant", actor_id="main",
                type="main.wait_requested", payload={"operation_ids": ["calc"]},
            ),
        )
        self.events.receive(EventInput(
            **scope, actor_kind="user", actor_id=str(self.owner.id),
            type="user.message.received", payload={"content": [{"type": "text", "text": "进度？"}]},
        ))
        assert self.start().goal["status"] == "waiting"
        assert self.finish()["waiting_for"] == ["计算 calc"]
        assert not self.events.dispatch(self.task, "poll").request
        self.events.receive(EventInput(
            **scope, actor_kind="mcp", actor_id="compute", type="mcp.operation.completed",
            payload={"operation_id": "calc", "tool_call_id": "call", "output": {"n": 5}},
        ))
        request = self.start()
        assert request.goal["status"] == "running"
        assert request.wakeups[0].output == {"n": 5}

    def test_cancel_retires_claimed_results_but_keeps_the_question(self):
        self.start()
        scope = {"research_task_id": self.task, "correlation_id": self.run}
        self.events.wait_for_operations(
            self.task, self.run, EventInput(
                **scope, actor_kind="main_assistant", actor_id="main",
                type="main.wait_requested", payload={"operation_ids": ["calc"]},
            ),
        )
        self.events.receive(EventInput(
            **scope, actor_kind="mcp", actor_id="compute", type="mcp.operation.completed",
            payload={"operation_id": "calc", "tool_call_id": "call", "output": {"n": 5}},
        ))
        self.events.receive(EventInput(
            **scope, actor_kind="user", actor_id=str(self.owner.id),
            type="user.message.received", payload={"content": [{"type": "text", "text": "进度？"}]},
        ))
        assert self.events.dispatch(self.task, "pending").request.wakeups
        self.client.post(f"{self.url}/{self.goal['id']}/cancel")
        assert not self.events.deliver_pending_run("pending", lambda _: None)
        request = self.start()
        assert not request.goal and not request.wakeups
        assert request.message.content[0].text == "进度？"

    @pytest.mark.parametrize("output", [{}, {"hits": ["A"]}])
    def test_repeating_compute_wait_warns_then_pauses(self, settings, output):
        settings.GOAL_WARN_AFTER = 1
        settings.GOAL_PAUSE_AFTER_WARNING = 1
        # A first result is new evidence, subsequent identical results are not.
        warning = 2 if output else 1
        for index in range(warning + 2):
            self.start()
            call = str(uuid4())
            operation = str(uuid4())
            scope = {"research_task_id": self.task, "correlation_id": self.run}
            details = {
                "operation_id": operation, "tool_call_id": call,
                "tool_name": "compute_properties",
            }
            EventConsumer().handle_event(SSEEvent(
                id=str(uuid4()), session_id=self.task, type="tool_call.started",
                created_at=datetime.now(UTC),
                data={
                    "tenant_id": str(self.owner.tenant_id), "tool_call_id": call,
                    "tool_name": "compute_properties", "review_result": "allow",
                    "mcp_server": "compute", "input": {"q": "A", "request_id": call},
                },
            ))
            self.events.receive(EventInput(
                **scope, actor_kind="main_assistant", actor_id="main",
                type="mcp.operation.started", payload={**details, "run_id": self.run},
            ))
            self.events.wait_for_operations(self.task, self.run, EventInput(
                **scope, actor_kind="main_assistant", actor_id="main",
                type="main.wait_requested", payload={"operation_ids": [operation]},
            ))
            saved = self.client.get(self.url).json()["goals"][0]
            if index < warning:
                assert not saved["notice"]
            elif index == warning:
                assert "调整策略" in saved["notice"] and saved["status"] == "waiting"
            else:
                assert saved["status"] == "paused"
            self.events.receive(EventInput(
                **scope, actor_kind="mcp", actor_id="compute", type="mcp.operation.completed",
                payload={**details, "output": output},
            ))
        assert not self.events.dispatch(self.task, "paused").request
        resumed = self.client.post(f"{self.url}/{self.goal['id']}/resume")
        assert resumed.json()["goal"]["status"] == "waiting"
        assert self.start().wakeups[0].operation_id == operation
