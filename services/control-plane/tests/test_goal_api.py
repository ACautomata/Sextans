from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Barrier
from uuid import uuid4

import pytest
from adapter.db.event_repository import DjangoEventRepository
from adapter.db.repositories import DjangoSessionRepository
from adapter.db.session.models import ToolCall
from adapter.web.goal_messages import GoalMessages
from application.events.model import EventInput
from application.session.use_case import RecordSessionStatus
from django.conf import settings
from django.db import connections
from django.test import Client
from sextans.common import InternalToken
from test_artifact_api import TestArtifactApi as ArtifactFixtures
from test_collaboration_api import TestCollaborationApi as CollaborationFixtures
from testsupport.rbac_fixtures import tenants, users


class TestGoalIntent:
    @pytest.mark.parametrize(("text", "expected"), [
        ("设置自主目标：判断样品是否合格", ("start", "判断样品是否合格")),
        ("设置自主目标：解释 X 是什么", ("start", "解释 X 是什么")),
        ("把自主目标改为：验证是否可行", ("revise", "验证是否可行")),
        ("请把分析也许存在的风险设为自主目标", ("start", "分析也许存在的风险")),
        ("设置自主目标：解释自主目标是什么", ("start", "解释自主目标是什么")),
        ("设置自主目标是什么意思", None),
        ("设置自主目标 是什么意思", None),
        ("要不要设置自主目标？", ("clarify", "")),
        ("请设置自主目标：寻找五个候选？", ("clarify", "")),
    ])
    def test_question_words_inside_objective_are_not_command_ambiguity(self, text, expected):
        assert GoalMessages.parse(text) == expected


@pytest.mark.django_db(databases=["default", "session"])
class TestGoalApi:
    def test_create_once_and_restore(self):
        owner = users.create(tenant=tenants.create())
        client = Client()
        users.login(client, owner)
        task = client.post("/api/sessions", {}, content_type="application/json").json()["session"]
        url = f"/api/sessions/{task['id']}/goals"
        assert client.get(url).json()["goals"] == []
        payload = {"objective": "寻找五个候选", "request_id": str(uuid4())}
        created = client.post(url, payload, content_type="application/json")
        assert created.status_code == 201, created.content
        goal = created.json()["goal"]
        assert goal["objective"] == "寻找五个候选"
        assert goal["status"] == "running"
        assert client.post(url, payload, content_type="application/json").json()["goal"] == goal
        assert client.get(url).json()["goals"] == [goal]

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_competing_requests_never_replace_the_winner(self):
        owner = users.create(tenant=tenants.create())
        client = Client()
        users.login(client, owner)
        task = client.post("/api/sessions", {}, content_type="application/json").json()["session"]
        url = f"/api/sessions/{task['id']}/goals"
        start = Barrier(2)

        def submit(objective):
            try:
                worker = Client()
                worker.cookies = client.cookies.copy()
                start.wait(timeout=10)
                return worker.post(
                    url,
                    {"objective": objective, "request_id": str(uuid4())},
                    content_type="application/json",
                )
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(submit, ["检索", "验证"]))
        assert sorted(r.status_code for r in responses) == [201, 409]
        winner = next(r.json()["goal"] for r in responses if r.status_code == 201)
        assert client.get(url).json()["goals"] == [winner]

    def test_cancellation_is_scoped_and_does_not_revive_or_replace_history(self):
        tenant = tenants.create()
        owner = users.create(tenant=tenant)
        client = Client()
        users.login(client, owner)
        task = client.post("/api/sessions", {}, content_type="application/json").json()["session"]
        url = f"/api/sessions/{task['id']}/goals"
        payload = {"objective": "检索", "request_id": str(uuid4())}
        goal = client.post(url, payload, content_type="application/json").json()["goal"]
        cancel = f"{url}/{goal['id']}/cancel"
        for actor, status in (
            (users.create(tenant=tenant, role="viewer"), 403),
            (users.create(tenant=tenant, role="admin"), 403),
            (users.create(tenant=tenant), 403),
            (users.create(tenant=tenants.create()), 404),
        ):
            other = Client()
            users.login(other, actor)
            assert other.post(url, payload, content_type="application/json").status_code == status
            assert other.post(cancel).status_code == status
            if actor.role == "viewer":
                assert other.get(url).json()["goals"] == [goal]

        cancelled = client.post(cancel).json()["goal"]
        assert cancelled["status"] == "cancelled"
        second = client.post(
            url, {**payload, "request_id": str(uuid4())}, content_type="application/json"
        ).json()["goal"]
        assert second["id"] != goal["id"]
        assert client.post(cancel).json()["goal"] == cancelled
        assert (
            client.post(url, payload, content_type="application/json").json()["goal"] == cancelled
        )
        assert client.get(url).json()["goals"] == [second, cancelled]

    def test_creating_goal_dispatches_once_without_fabricating_input(self):
        owner = users.create(tenant=tenants.create())
        client = Client()
        users.login(client, owner)
        task = client.post("/api/sessions", {}, content_type="application/json").json()["session"]
        url = f"/api/sessions/{task['id']}/goals"
        payload = {"objective": "寻找五个候选", "request_id": str(uuid4())}
        goal = client.post(url, payload, content_type="application/json").json()["goal"]
        client.post(url, payload, content_type="application/json")
        events = DjangoEventRepository()
        request = events.dispatch(task["id"], "goal-run").request
        assert request is not None
        assert request.message is None
        assert request.goal["id"] == goal["id"]
        events.release_run(task["id"], "goal-run")
        assert events.dispatch(task["id"], "second-run").request is None

    @pytest.mark.parametrize("action", ["block_goal", "complete_goal", "revise"])
    def test_only_current_main_can_report_and_conclude(self, action):
        owner = users.create(tenant=tenants.create())
        client = Client()
        users.login(client, owner)
        task = client.post("/api/sessions", {}, content_type="application/json").json()["session"]
        url = f"/api/sessions/{task['id']}/goals"
        payload = {"objective": "解释现象", "request_id": str(uuid4())}
        goal = client.post(url, payload, content_type="application/json").json()["goal"]
        request = DjangoEventRepository().dispatch(task["id"], "goal-run").request

        def invoke(name, args, actor="main", revision=1):
            token = InternalToken.issue(
                secret=settings.INTERNAL_JWT_SECRET,
                tenant_id=str(request.tenant_id),
                user_id=str(owner.id),
                session_id=task["id"],
                request_id="goal-run",
                actor_id=actor,
                actor_kind="main_assistant" if actor == "main" else "teammate",
                scope="runtime:goal",
            )
            return Client().post(
                f"/internal/research-tasks/{task['id']}/goal",
                {
                    "id": goal["id"],
                    "revision": revision,
                    "tool": name,
                    "args": args,
                },
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )

        assert invoke("update_goal_progress", {"progress": "检索"}, "teammate:x").status_code == 403
        for text in ["检索", " 检索 "]:
            assert invoke("update_goal_progress", {"progress": text}).json()["ok"]
        assert client.get(url).json()["goals"][0]["progress"] == ["检索"]
        history = client.get(f"/api/sessions/{task['id']}/messages").json()["messages"]
        assert [row["content"][0]["text"] for row in history].count("自主目标进展：检索") == 1
        result = {
            "summary": "定性判断",
            "requirements": [
                {
                    "requirement": "解释现象",
                    "satisfied": True,
                    "evidence": "浓度升高导致黏度升高",
                    "limitations": "缺少重复实验",
                }
            ],
        }
        assert not invoke("complete_goal", result, revision=2).json()["ok"]
        assert not invoke(
            "complete_goal",
            {
                **result,
                "requirements": [{**result["requirements"][0], "artifact_ids": [str(uuid4())]}],
            },
        ).json()["ok"]
        session = DjangoSessionRepository().get(request.tenant_id, request.session_id)
        artifact = ArtifactFixtures().seed_artifact(session)
        for name, output in [
            ("get_goal", {"objective": "解释现象"}),
            ("query", None),
            ("query", {}),
            ("query", {"ok": True}),
            ("query", {"pending": True, "operation_id": "op"}),
            ("publish", {"artifact_card": {"title": "未保存"}}),
            ("query", {"artifact_id": str(artifact.id)}),
        ]:
            ref = str(uuid4())
            ToolCall.objects.create(
                session_id=session.id, tenant_id=session.tenant_id, tool_call_id=ref,
                tool_name=name, output=output, status="success", created_at=datetime.now(UTC),
            )
            requirement = {**result["requirements"][0], "tool_call_ids": [ref]}
            cited = {**result, "requirements": [requirement]}
            assert not invoke("complete_goal", cited).json()["ok"]
        cited = {
            **result,
            "requirements": [{**result["requirements"][0], "artifact_ids": [str(artifact.id)]}],
        }
        assert not invoke("complete_goal", cited).json()["ok"]
        approved = client.patch(
            f"/api/sessions/{task['id']}/artifacts/{artifact.id}",
            {"action": "confirm"},
            content_type="application/json",
        )
        assert approved.status_code == 200
        assert not invoke("complete_goal", cited).json()["ok"]
        if action == "revise":
            client.post(
                f"/api/sessions/{task['id']}/messages",
                {"content": "请修改自主目标为给出实验依据"},
                content_type="application/json",
            )
            assert not invoke("complete_goal", result).json()["ok"]
            assert not invoke("complete_goal", result, revision=2).json()["ok"]
            assert client.get(url).json()["goals"][0]["status"] == "running"
            return
        if action == "block_goal":
            result = {"partial_results": "一条记录", "attempts": "查看文献", "missing": "原始数据"}
        assert invoke(action, result).json()["ok"]
        saved = client.get(url).json()["goals"][0]
        assert saved["status"] == ("blocked" if action == "block_goal" else "completed")
        assert saved["report"]["summary" if action == "complete_goal" else "missing"] in (
            "定性判断",
            "原始数据",
        )

        resume = f"{url}/{goal['id']}/resume"
        assert client.post(resume).status_code == 409
        if action == "block_goal":
            resumed = client.post(resume, {"supplement": "原始数据见附件"})
            assert resumed.json()["goal"]["status"] == "running"
            assert not invoke("complete_goal", result).json()["ok"]

    def test_cancel_between_dispatch_and_delivery_retires_pending_start(self):
        owner = users.create(tenant=tenants.create())
        client = Client()
        users.login(client, owner)
        task = client.post("/api/sessions", {}, content_type="application/json").json()["session"]
        url = f"/api/sessions/{task['id']}/goals"
        payload = {"objective": "比较", "request_id": str(uuid4())}
        goal = client.post(url, payload, content_type="application/json").json()["goal"]
        events = DjangoEventRepository()
        assert events.dispatch(task["id"], "old").request
        client.post(f"{url}/{goal['id']}/cancel")
        starts = []
        assert not events.deliver_pending_run("old", starts.append)
        assert not starts
        client.post(url, {**payload, "request_id": str(uuid4())}, content_type="application/json")
        assert events.dispatch(task["id"], "next").request

    def test_pause_and_resume_once(self):
        owner = users.create(tenant=tenants.create())
        client = Client()
        users.login(client, owner)
        task = client.post("/api/sessions", {}, content_type="application/json").json()["session"]
        url = f"/api/sessions/{task['id']}/goals"
        payload = {"objective": "比较", "request_id": str(uuid4())}
        goal = client.post(url, payload, content_type="application/json").json()["goal"]
        control = f"{url}/{goal['id']}"
        events = DjangoEventRepository()
        assert client.post(f"{control}/pause").json()["goal"]["status"] == "paused"
        assert events.dispatch(task["id"], "paused").request is None
        for _ in range(2):
            assert client.post(f"{control}/resume").json()["goal"]["status"] == "running"
        history = client.get(f"/api/sessions/{task['id']}/messages").json()["messages"]
        texts = [message["content"][0]["text"] for message in history]
        assert texts.count("自主目标已暂停。") == texts.count("自主目标已恢复。") == 1
        assert events.dispatch(task["id"], "resumed").request.goal["id"] == goal["id"]
        client.post(f"{control}/cancel")
        assert client.post(f"{control}/resume").status_code == 409

    @pytest.mark.parametrize("action", ["stop", "pause", "cancel"])
    def test_late_result_only_wakes_on_authorized_resume(self, action):
        owner = users.create(tenant=tenants.create())
        client = Client()
        users.login(client, owner)
        task = client.post("/api/sessions", {}, content_type="application/json").json()["session"]
        url = f"/api/sessions/{task['id']}/goals"
        payload = {"objective": "比较", "request_id": str(uuid4())}
        goal = client.post(url, payload, content_type="application/json").json()["goal"]
        control = f"{url}/{goal['id']}"
        events = DjangoEventRepository()
        request = events.dispatch(task["id"], "compute").request
        assert events.deliver_pending_run("compute", lambda _: None)
        scope = dict(
            research_task_id=request.session_id, actor_kind="mcp",
            actor_id="properties", correlation_id="compute",
        )
        events.wait_for_operations(
            request.session_id, "compute", EventInput(
                **scope, type="main.wait_requested", payload={"operation_ids": ["op"]},
            )
        )
        waiting = client.get(url).json()["goals"][0]
        assert waiting["status"] == "waiting"
        assert waiting["waiting_for"] == ["计算 op"]
        if action == "stop":
            client.post(f"/api/sessions/{task['id']}/stop")
        else:
            client.post(f"{control}/{action}")
        expected = "cancelled" if action == "cancel" else "paused"
        assert client.get(url).json()["goals"][0]["status"] == expected
        events.receive(EventInput(
            **scope, type="mcp.operation.completed",
            payload={"operation_id": "op", "tool_call_id": "call", "output": {"result": 3}},
        ))
        assert events.dispatch(task["id"], "late").request is None
        if action != "cancel":
            client.post(f"{control}/resume")
            resumed = events.dispatch(task["id"], "resume").request
            assert [item.output for item in resumed.wakeups] == [{"result": 3}]
            client.post(f"{control}/pause")
            starts = []
            assert not events.deliver_pending_run("resume", starts.append)
            assert not starts
            client.post(f"{control}/resume")
            retried = events.dispatch(task["id"], "retried").request
            assert [item.output for item in retried.wakeups] == [{"result": 3}]
        else:
            client.post(
                url, {**payload, "request_id": str(uuid4())}, content_type="application/json"
            )
            assert not events.dispatch(task["id"], "replacement").request.wakeups

    def test_goal_waits_for_both_compute_and_teammate_once(self):

        owner = users.create(tenant=tenants.create())
        client = Client()
        users.login(client, owner)
        task = client.post("/api/sessions", {}, content_type="application/json").json()["session"]
        url = f"/api/sessions/{task['id']}/goals"
        client.post(url, {"objective": "比较", "request_id": str(uuid4())},
                    content_type="application/json")
        events = DjangoEventRepository()
        request = events.dispatch(task["id"], "research").request
        assert events.deliver_pending_run("research", lambda _: None)
        teammate = CollaborationFixtures().call_create(
            request.session_id, request.tenant_id, request.user_id
        ).json()["operation_id"]
        scope = dict(research_task_id=request.session_id, actor_kind="main_assistant",
                     actor_id="main", correlation_id="research")
        events.wait_for_operations(
            request.session_id, "research", EventInput(
                **scope, type="main.wait_requested", payload={"operation_ids": ["op", teammate]},
            )
        )
        assert client.get(url).json()["goals"][0]["waiting_for"] == [
            "计算 op", "协作者 文献调查员",
        ]
        events.receive(EventInput(
            **scope, type="collaboration.message.received",
            payload={"message_id": str(uuid4()), "content": "无关消息"},
        ))
        for operation in ["other", "op"]:
            events.receive(EventInput(
                **scope, type="mcp.operation.completed",
                payload={"operation_id": operation, "tool_call_id": "call", "output": {}},
            ))
            assert events.dispatch(task["id"], "early").request is None
        assert client.get(url).json()["goals"][0]["waiting_for"] == ["协作者 文献调查员"]
        for _ in range(2):
            events.receive(EventInput(
                **scope, type="teammate.completed",
                payload={"operation_id": teammate, "tool_call_id": "team", "output": {}},
            ))
        wake = events.dispatch(task["id"], "wake").request
        assert wake.goal["status"] == "running"
        assert [item.operation_id for item in wake.wakeups] == ["op", teammate]

    def test_goal_waiting_for_approval_only_resumes_the_matching_rejection(self):

        owner = users.create(tenant=tenants.create())
        client = Client()
        users.login(client, owner)
        task = client.post("/api/sessions", {}, content_type="application/json").json()["session"]
        url = f"/api/sessions/{task['id']}/goals"
        client.post(url, {"objective": "比较", "request_id": str(uuid4())},
                    content_type="application/json")
        events = DjangoEventRepository()
        request = events.dispatch(task["id"], "approval").request
        assert events.deliver_pending_run("approval", lambda _: None)
        RecordSessionStatus(DjangoSessionRepository()).execute(
            request.tenant_id, request.session_id, "interrupted", "approval"
        )
        events.release_run(request.session_id, "approval")
        goal = client.get(url).json()["goals"][0]
        assert goal["status"] == "waiting"
        assert goal["waiting_for"] == ["人工确认"]
        for run in ["old", "approval"]:
            decision = EventInput(
                research_task_id=request.session_id, actor_kind="user", actor_id=str(owner.id),
                type="interrupt.rejected", causal_id=run, correlation_id="gate",
                payload={"run_id": run, "interrupt_id": "gate", "idempotency_key": run,
                         "response": {"action": "reject"}},
            )
            events.receive(decision)
            events.receive(decision)
            resumed = events.dispatch(task["id"], "review").request
            if run == "old":
                assert resumed is None
        assert resumed.goal["status"] == "running"
        assert resumed.resume.response.action == "reject"

    def test_explicit_user_goal_and_revision_at_next_dispatch(self):
        client = Client()
        users.login(client, users.create(tenant=tenants.create()))
        task = client.post("/api/sessions", {}, content_type="application/json").json()["session"]
        url = f"/api/sessions/{task['id']}"
        def send(text, key):
            return client.post(
                f"{url}/messages", {"content": text},
                content_type="application/json", HTTP_IDEMPOTENCY_KEY=key,
            ).json()
        send("请设置自主目标：寻找五个候选", "start")
        goal = client.get(f"{url}/goals").json()["goals"][0]
        assert goal["objective"] == "寻找五个候选"
        events = DjangoEventRepository()
        request = events.dispatch(task["id"], "one").request
        assert request.goal["revision"] == 1
        assert events.deliver_pending_run("one", lambda _: None)
        send("把自主目标改为：寻找七个候选", "change")
        send("把自主目标改为：寻找七个候选", "change")
        DjangoSessionRepository().release_run(
            request.tenant_id, request.session_id, datetime.now(UTC), run_id="one",
        )
        updated = events.dispatch(task["id"], "two").request.goal
        assert updated["id"] == goal["id"]
        assert updated["revision"] == 2
        assert updated["original"] == "寻找五个候选"
        assert updated["objective"] == "寻找七个候选"

    def test_intent_clarification_paused_revision_and_interrupted_question(self):
        owner = users.create(tenant=tenants.create())
        client = Client()
        users.login(client, owner)
        task = client.post("/api/sessions", {}, content_type="application/json").json()["session"]
        url = f"/api/sessions/{task['id']}"

        def send(content):
            return client.post(
                f"{url}/messages", {"content": content}, content_type="application/json",
            ).json()

        reply = send("请设置自主目标：寻找五个候选？")
        assert "是否" in reply["goal_reply"]["content"][0]["text"]
        assert not client.get(f"{url}/goals").json()["goals"]
        send("请将寻找五个候选设为自主目标")
        send("暂停自主目标")
        send("请将当前自主目标修改为寻找六个候选")
        goal = client.get(f"{url}/goals").json()["goals"][0]
        assert goal["status"] == "paused"
        assert goal["previous_objectives"] == ["寻找五个候选"]
        assert goal["objective"] == "寻找六个候选"
        events = DjangoEventRepository()
        assert not events.dispatch(task["id"], "paused").request
        send("恢复自主目标")
        request = events.dispatch(task["id"], "approval").request
        assert events.deliver_pending_run("approval", lambda _: None)
        DjangoSessionRepository().set_run_state(
            request.tenant_id, request.session_id, "interrupted", datetime.now(UTC),
            expected_active_run_id="approval", expected_states=("running",),
        )
        send("设置自主目标是什么意思")
        assert send("当前自主目标是什么？")["message"]["role"] == "user"
        send("把自主目标改为：寻找七个候选")
        assert not events.dispatch(task["id"], "bypass").request
        assert client.get(url).json()["session"]["run_state"] == "interrupted"
        assert client.get(f"{url}/goals").json()["goals"][0]["revision"] == 3

    def test_messages_from_other_actors_never_authorize_goals(self):
        client = Client()
        users.login(client, users.create(tenant=tenants.create()))
        task = client.post("/api/sessions", {}, content_type="application/json").json()["session"]
        events = DjangoEventRepository()
        content = "请设置自主目标：寻找五个候选"
        events.receive(EventInput(
            research_task_id=task["id"], actor_kind="teammate", actor_id="teammate:x",
            correlation_id="chat", type="collaboration.message.received",
            payload={"message": {"content": content}},
        ))
        events.receive(EventInput(
            research_task_id=task["id"], actor_kind="mcp", actor_id="search",
            correlation_id="tool", type="mcp.operation.completed",
            payload={"operation_id": "op", "tool_call_id": "call", "output": {"text": content}},
        ))
        assert events.dispatch(task["id"], "team").request.goal is None
        url = f"/api/sessions/{task['id']}"
        question = client.post(
            f"{url}/messages", {"content": "设置自主目标是什么意思"},
            content_type="application/json",
        ).json()
        assert "goal_reply" not in question
        assert not client.get(f"{url}/goals").json()["goals"]

    def test_budget_follows_goal_on_refresh_and_dispatch(self):
        owner = users.create(tenant=tenants.create())
        client = Client()
        users.login(client, owner)
        task = client.post("/api/sessions", {}, content_type="application/json").json()["session"]
        url = f"/api/sessions/{task['id']}/goals"
        payload = {"objective": "检索", "request_id": str(uuid4()), "budget": 100}
        goal = client.post(url, payload, content_type="application/json").json()["goal"]
        assert goal["budget"] == 100 and goal["used"] == 0
        assert client.get(url).json()["goals"] == [goal]
        request = DjangoEventRepository().dispatch(task["id"], "goal-run").request
        assert request.goal["budget"] == 100

    @pytest.mark.parametrize("missing", [False, True])
    def test_late_calls_charge_once_and_only_explicit_funded_resume_restarts(self, missing):
        owner = users.create(tenant=tenants.create())
        client = Client()
        users.login(client, owner)
        task = client.post("/api/sessions", {}, content_type="application/json").json()["session"]
        url = f"/api/sessions/{task['id']}/goals"
        payload = {"objective": "检索", "request_id": str(uuid4()), "budget": 100}
        goal = client.post(url, payload, content_type="application/json").json()["goal"]
        controls = f"{url}/{goal['id']}"
        request = DjangoEventRepository().dispatch(task["id"], "goal-run").request
        token = InternalToken.issue(
            secret=settings.INTERNAL_JWT_SECRET,
            tenant_id=str(request.tenant_id),
            user_id=str(owner.id),
            session_id=task["id"],
            request_id="goal-run",
            actor_id="main",
            actor_kind="main_assistant",
            scope="runtime:goal-budget",
        )

        def meter(call, **data):
            return Client().post(
                f"/internal/research-tasks/{task['id']}/goal-budget",
                {"id": goal["id"], "call_id": str(call), **data},
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {token}",
            )

        first, late = uuid4(), uuid4()
        assert meter(first).status_code == meter(late).status_code == 200
        if missing:
            assert meter(first, tokens=None).status_code == 200
            paused = client.get(url).json()["goals"][0]
            assert paused["usage_unresolved"] and paused["status"] == "paused"
            assert "追加额度" in paused["notice"] and "取消目标后重新设置" in paused["notice"]
            assert client.post(f"{controls}/budget", {"budget": 200}).status_code == 409
            assert meter(uuid4()).status_code == 409
            assert client.post(f"{controls}/resume").status_code == 409
        assert meter(first, tokens=100).status_code == 200
        assert meter(uuid4()).status_code == 409
        assert meter(late, tokens=25).status_code == meter(late, tokens=25).status_code == 200
        saved = client.get(url).json()["goals"][0]
        assert saved["used"] == 125 and saved["status"] == "paused"
        assert "尚未核实" not in saved["notice"]
        assert not saved["usage_unresolved"]
        assert client.post(f"{controls}/resume").status_code == 409
        top_up = {"budget": 150}
        for _ in range(2):
            saved = client.post(
                f"{controls}/budget", top_up, content_type="application/json"
            ).json()["goal"]
            assert saved["budget"] == 150 and saved["status"] == "paused"
        assert client.post(f"{controls}/resume").json()["goal"]["status"] == "running"
