from __future__ import annotations

from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from runtime_app.llm import ScriptedToolModel
from sextans_contracts import TeammateBudget, TeammateRunRequest


@pytest.mark.asyncio
async def test_teammate_runs_on_independent_context_and_does_not_enter_main_registry() -> None:
    from runtime_app.collaboration import TeammateRunCoordinator
    from runtime_app.events import NullEventWriter
    from runtime_app.graph import ReActGraph
    from runtime_app.runner import RunOrchestrator

    task_id = uuid4()
    teammate_id = uuid4()
    model = ScriptedToolModel(turns=[AIMessage(content="独立结论")])
    graph = ReActGraph(model, checkpointer=InMemorySaver()).compile()
    orchestrator = RunOrchestrator(graph, NullEventWriter())
    coordinator = TeammateRunCoordinator(orchestrator)
    request = TeammateRunRequest(
        research_task_id=task_id,
        teammate_id=teammate_id,
        actor_id=f"teammate:{teammate_id}",
        tenant_id=uuid4(),
        user_id=uuid4(),
        role="member",
        name="调查员",
        task="独立完成调查",
        tools=["search_compounds"],
        context_refs=[],
        budget=TeammateBudget(max_tool_calls=2, timeout_seconds=30),
        run_id="teammate-run-1",
        request_id="teammate-request-1",
    )
    await coordinator.execute(request)
    snapshot = await graph.aget_state({"configurable": {"thread_id": f"teammate:{teammate_id}"}})
    assert snapshot.values["actor_id"] == f"teammate:{teammate_id}"
    assert snapshot.values["actor_kind"] == "teammate"
    assert snapshot.values["allowed_tools"] == ["search_compounds", "suggest_teammate"]
    assert snapshot.values["messages"][0].content == "独立完成调查"
    assert snapshot.values["session_id"] == str(task_id)
    assert not snapshot.values["run_id"].startswith("main-")


@pytest.mark.asyncio
async def test_assigned_tool_budget_denies_further_side_effects() -> None:
    from runtime_app.collaboration import TeammateRunCoordinator
    from runtime_app.events import NullEventWriter
    from runtime_app.graph import ReActGraph
    from runtime_app.runner import RunOrchestrator
    from runtime_app.skills.catalog import ToolCatalog, ToolDefinition
    from runtime_app.tools import ToolContext

    calls = []

    class Search:
        async def invoke(self, args, context: ToolContext):
            calls.append(args)
            return {"ok": True, "items": ["one"]}

    task_id = uuid4()
    teammate_id = uuid4()
    model = ScriptedToolModel(
        turns=[
            AIMessage(
                content="",
                tool_calls=[{"name": "search_compounds", "args": {"query": "one"}, "id": "call-1"}],
            ),
            AIMessage(
                content="",
                tool_calls=[{"name": "search_compounds", "args": {"query": "two"}, "id": "call-2"}],
            ),
            AIMessage(content="预算内已完成"),
        ]
    )
    catalog = ToolCatalog(
        [
            ToolDefinition(
                name="search_compounds",
                description="search",
                args_schema={"type": "object", "properties": {"query": {"type": "string"}}},
                mcp_server="compound",
            )
        ]
    )
    graph = ReActGraph(
        model, tools={"search_compounds": Search()}, checkpointer=InMemorySaver(), catalog=catalog
    ).compile()
    request = TeammateRunRequest(
        research_task_id=task_id,
        teammate_id=teammate_id,
        actor_id=f"teammate:{teammate_id}",
        tenant_id=uuid4(),
        user_id=uuid4(),
        role="member",
        name="调查员",
        task="预算测试",
        tools=["search_compounds"],
        context_refs=[],
        budget=TeammateBudget(max_tool_calls=1, timeout_seconds=30),
        run_id="teammate-budget-run",
        request_id="teammate-budget-request",
    )
    await TeammateRunCoordinator(RunOrchestrator(graph, NullEventWriter())).execute(request)
    snapshot = await graph.aget_state({"configurable": {"thread_id": f"teammate:{teammate_id}"}})
    tool_messages = [message for message in snapshot.values["messages"] if message.type == "tool"]
    assert len(calls) == 1
    assert any("TOOL_CALL_BUDGET_EXCEEDED" in message.content for message in tool_messages)


def test_raw_archive_preserves_teammate_actor_identity() -> None:
    from runtime_app.archive.capture import ArchiveCapture

    actor = ArchiveCapture(None).actor_for(
        {
            "tenant_id": str(uuid4()),
            "user_id": str(uuid4()),
            "session_id": str(uuid4()),
            "run_id": "teammate-run",
            "role": "member",
            "actor_kind": "teammate",
            "actor_id": "teammate:1234",
        }
    )
    assert actor.kind == "teammate"
    assert actor.id == "teammate:1234"


@pytest.mark.asyncio
async def test_duplicate_teammate_run_recovers_same_checkpoint_without_second_model_turn() -> None:
    from runtime_app.collaboration import TeammateRunCoordinator
    from runtime_app.events import NullEventWriter
    from runtime_app.graph import ReActGraph
    from runtime_app.runner import RunOrchestrator

    task_id = uuid4()
    teammate_id = uuid4()
    model = ScriptedToolModel(turns=[AIMessage(content="只应执行一次")])
    checkpointer = InMemorySaver()
    graph = ReActGraph(model, checkpointer=checkpointer).compile()
    orchestrator = RunOrchestrator(graph, NullEventWriter())
    request = TeammateRunRequest(
        research_task_id=task_id,
        teammate_id=teammate_id,
        actor_id=f"teammate:{teammate_id}",
        tenant_id=uuid4(),
        user_id=uuid4(),
        role="member",
        name="调查员",
        task="重复启动恢复",
        tools=[],
        context_refs=[],
        budget=TeammateBudget(max_tool_calls=1, timeout_seconds=30),
        run_id="stable-teammate-run",
        request_id="stable-teammate-request",
    )
    coordinator = TeammateRunCoordinator(orchestrator)
    await coordinator.execute(request)
    await coordinator.execute(request)
    snapshot = await graph.aget_state({"configurable": {"thread_id": f"teammate:{teammate_id}"}})
    assert sum(message.type == "ai" for message in snapshot.values["messages"]) == 1


@pytest.mark.asyncio
async def test_postgres_checkpoint_survives_runtime_replacement_without_duplicate_model_turn() -> (
    None
):
    from django.db import connections
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
    from psycopg import AsyncConnection
    from psycopg.rows import dict_row
    from psycopg_pool import AsyncConnectionPool
    from runtime_app.collaboration import TeammateRunCoordinator
    from runtime_app.events import NullEventWriter
    from runtime_app.graph import ReActGraph
    from runtime_app.runner import RunOrchestrator

    database = connections["default"].settings_dict
    from psycopg.conninfo import make_conninfo

    dsn = make_conninfo(
        host=database["HOST"],
        port=database["PORT"],
        dbname=database["NAME"],
        user=database["USER"],
        password=database["PASSWORD"],
        options="-c search_path=runtime_checkpoint",
    )
    async with await AsyncConnection.connect(dsn, autocommit=True) as connection:
        await connection.execute("CREATE SCHEMA IF NOT EXISTS runtime_checkpoint")
    pool = AsyncConnectionPool(
        conninfo=dsn,
        open=False,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
    )
    await pool.open()
    try:
        checkpointer = AsyncPostgresSaver(pool)
        await checkpointer.setup()
        task_id = uuid4()
        teammate_id = uuid4()
        request = TeammateRunRequest(
            research_task_id=task_id,
            teammate_id=teammate_id,
            actor_id=f"teammate:{teammate_id}",
            tenant_id=uuid4(),
            user_id=uuid4(),
            role="member",
            name="恢复调查员",
            task="进程替换后不得重复执行",
            tools=[],
            context_refs=[],
            budget=TeammateBudget(max_tool_calls=1, timeout_seconds=30),
            run_id="persistent-teammate-run",
            request_id="persistent-teammate-request",
        )
        first_graph = ReActGraph(
            ScriptedToolModel(turns=[AIMessage(content="持久结论")]),
            checkpointer=checkpointer,
        ).compile()
        await TeammateRunCoordinator(RunOrchestrator(first_graph, NullEventWriter())).execute(
            request
        )

        replacement_graph = ReActGraph(
            ScriptedToolModel(turns=[AIMessage(content="不应出现的第二次模型响应")]),
            checkpointer=checkpointer,
        ).compile()
        await TeammateRunCoordinator(RunOrchestrator(replacement_graph, NullEventWriter())).execute(
            request
        )
        snapshot = await replacement_graph.aget_state(
            {"configurable": {"thread_id": f"teammate:{teammate_id}"}}
        )
        ai_text = [
            message.content for message in snapshot.values["messages"] if message.type == "ai"
        ]
        assert ai_text == ["持久结论"]
    finally:
        await pool.close()
