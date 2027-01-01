from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from pydantic import ValidationError
from runtime.app.skills.catalog import ToolCatalog
from sextans.contracts import RuntimeRunRequest
from test_auto_compaction import CompactionHarness


class TestGoalRuntime:
    def test_incomplete_goal_cannot_enter_a_run(self):
        with pytest.raises(ValidationError):
            RuntimeRunRequest(
                session_id=uuid4(), tenant_id=uuid4(), user_id=uuid4(), request_id="run",
                goal={"id": str(uuid4()), "status": "running"},
            )

    async def test_fixed_instructions_survive_tools_compaction_and_revision(self):
        harness = CompactionHarness(
            max_tokens=5000,
            catalog=ToolCatalog([ToolCatalog.default().get("get_goal")]),
            turns=[
                AIMessage(content="", tool_calls=[{"name": "get_goal", "args": {}, "id": "read"}]),
                AIMessage(content="继续查找"),
            ],
        )
        goal = dict(id=str(uuid4()), objective="五个候选", revision=1, status="running")
        request = RuntimeRunRequest(
            session_id=uuid4(),
            tenant_id=uuid4(),
            user_id=uuid4(),
            request_id="start",
            session_kind="research_task",
            goal=goal,
        )
        await harness.orchestrator.run(request, "first")
        assert len(harness.model.seen) == 2
        assert "五个候选" in harness.model.seen[1][-1].content
        history = harness.build_history(20, 16, 500)
        state = harness.base_state(request.session_id, history)
        state["goal"] = {**goal, "revision": 2, "objective": "六个候选"}
        config = {"configurable": {"thread_id": str(request.session_id)}}
        updated = await harness.compiled.ainvoke(state, config=config)
        assert len({id(prompt[0]) for prompt in harness.model.seen}) == 1
        marker = "处理反复出现的困难"
        for prompt in harness.model.seen:
            assert prompt[0].content.count(marker) == 1
            assert isinstance(prompt[2], HumanMessage)
        assert "五个候选" in harness.model.seen[0][2].content
        assert "六个候选" in harness.model.seen[-1][2].content
        assert any(m.additional_kwargs.get("derived_context") for m in harness.model.seen[-1])
        assert all(marker not in m.content for m in updated["messages"])
        for actor, data in [("teammate", goal), ("main_assistant", None)]:
            state.update(actor_kind=actor, goal=data, messages=[HumanMessage(content="提问")])
            await harness.compiled.ainvoke(state, config=config)
            assert marker not in harness.model.seen[-1][0].content
            if data:
                assert "五个候选" in harness.model.seen[-1][1].content

    async def test_main_reports_progress_without_activating_skills(self):
        recorded = []
        harness = CompactionHarness(
            max_tokens=40000,
            catalog=ToolCatalog.default(),
            tools={"update_goal_progress": lambda args: recorded.append(args) or {"ok": True}},
            turns=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "update_goal_progress",
                            "args": {"progress": "三个候选"},
                            "id": "p1",
                        }
                    ],
                )
            ],
        )
        request = RuntimeRunRequest(
            session_id=uuid4(),
            tenant_id=uuid4(),
            user_id=uuid4(),
            request_id="run",
            session_kind="research_task",
            goal=dict(id=str(uuid4()), objective="五个候选", revision=1, status="running"),
        )
        await harness.orchestrator.run(request, "run")
        assert recorded == [{"progress": "三个候选"}]

    async def test_verified_completion_unbinds_fixed_prefix_for_final_reply(self):
        harness = CompactionHarness(
            max_tokens=40000,
            catalog=ToolCatalog.default(),
            tools={"complete_goal": lambda args: {"ok": True, "status": "completed"}},
            turns=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "complete_goal",
                            "args": {
                                "requirements": [
                                    {
                                        "requirement": "核对",
                                        "satisfied": True,
                                        "limitations": "无",
                                        "evidence": "已核对",
                                    }
                                ],
                                "summary": "已完成",
                            },
                            "id": "c",
                        }
                    ],
                )
            ],
        )
        request = RuntimeRunRequest(
            session_id=uuid4(),
            tenant_id=uuid4(),
            user_id=uuid4(),
            request_id="run",
            session_kind="research_task",
            goal=dict(id=str(uuid4()), objective="核对", revision=1, status="running"),
        )
        await harness.orchestrator.run(request, "run")
        assert len(harness.model.seen) == 2
        assert "处理反复出现的困难" not in harness.model.seen[-1][0].content
