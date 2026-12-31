from datetime import UTC, datetime
from uuid import uuid4

import pytest
from adapter.db.event_repository import DjangoEventRepository
from adapter.events.consumer import EventConsumer
from asgiref.sync import async_to_sync, sync_to_async
from django.conf import settings
from django.test import Client
from langchain_core.messages import AIMessage
from runtime.app.skills.catalog import ToolCatalog
from sextans.common import InternalToken
from sextans.contracts import SSEEvent
from test_auto_compaction import CompactionHarness
from testsupport.rbac_fixtures import tenants, users


@pytest.mark.django_db(databases=["default", "session"])
class TestOfflineGoal:
    def test_three_then_five_after_restart(self):
        owner = users.create(tenant=tenants.create())
        client = Client()
        users.login(client, owner)
        task = client.post("/api/sessions", {}, content_type="application/json").json()["session"]
        url = f"/api/sessions/{task['id']}/goals"
        goal = client.post(
            url, {"objective": "寻找五个候选", "request_id": str(uuid4())},
            content_type="application/json",
        ).json()["goal"]

        def command(args):
            token = InternalToken.issue(
                secret=settings.INTERNAL_JWT_SECRET, tenant_id=str(owner.tenant_id),
                user_id=str(owner.id), session_id=task["id"], request_id=run,
                actor_id="main", actor_kind="main_assistant", scope="runtime:goal",
            )
            return Client().post(
                f"/internal/research-tasks/{task['id']}/goal",
                {"id": goal["id"], "revision": 1, "tool": tool, "args": args},
                HTTP_AUTHORIZATION=f"Bearer {token}", content_type="application/json",
            ).json()

        progress = "已找到 A、B、C"
        result = {
            "summary": "五个候选已齐",
            "requirements": [{
                "requirement": "五个候选", "satisfied": True,
                "evidence": "A、B、C、D、E", "limitations": "尚未实验验证",
            }],
        }
        for tool, args in [
            ("update_goal_progress", {"progress": progress}),
            ("complete_goal", result),
        ]:
            events = DjangoEventRepository()
            run = str(uuid4())
            assert events.dispatch(task["id"], run).request
            delivered = []
            for _ in range(2):
                DjangoEventRepository().deliver_pending_run(run, delivered.append)
            request, = delivered
            assert request.message is None
            runtime = CompactionHarness(
                max_tokens=40000, catalog=ToolCatalog.default(),
                tools={tool: sync_to_async(command)},
                turns=[
                    AIMessage(content="", tool_calls=[{"name": tool, "args": args, "id": run}]),
                    AIMessage(content=args.get("progress", "已完成")),
                ],
            )
            async_to_sync(runtime.orchestrator.run)(request, run)
            prompt = runtime.model.seen[0]
            assert sum(m.content.count("处理反复出现的困难") for m in prompt) == 1
            if tool == "complete_goal":
                assert progress in prompt[2].content
                assert not command(args)["ok"]
            idle = SSEEvent(
                id=str(uuid4()), session_id=task["id"], type="session.status",
                created_at=datetime.now(UTC),
                data={"tenant_id": str(owner.tenant_id), "run_id": run, "status": "idle"},
            )
            for _ in range(2):
                EventConsumer().handle_event(idle)
        assert not DjangoEventRepository().dispatch(task["id"], "late").request
        refreshed = Client()
        users.login(refreshed, owner)
        saved, = refreshed.get(url).json()["goals"]
        assert saved["status"] == "completed"
        assert saved["progress"] == [progress]
        assert saved["report"]["summary"] == result["summary"]
