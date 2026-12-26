from __future__ import annotations

import asyncio
import os
from uuid import uuid4

import httpx
import pytest
from django.db import connections
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg import AsyncConnection
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from runtime.app.archive.capture import ArchiveCapture
from runtime.app.collaboration import TeammateRunCoordinator
from runtime.app.config import Settings
from runtime.app.events import NullEventWriter
from runtime.app.graph import ReActGraph
from runtime.app.llm import ScriptedToolModel
from runtime.app.main import RuntimeApplication
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.catalog import ToolCatalog, ToolDefinition
from sextans.common import InternalToken
from sextans.contracts import TeammateBudget, TeammateRunRequest, TeamMessageView


class RecordingSearchTool:
    """Search tool double that records every invocation argument list."""

    def __init__(self, calls: list) -> None:
        self._calls = calls

    async def invoke(self, args, context):
        self._calls.append(args)
        return {"ok": True, "items": ["one"]}


class BusyTeammateCoordinator:
    """Coordinator double that holds execute open until the test releases it."""

    def __init__(self, release) -> None:
        self._release = release

    async def execute(self, request) -> None:
        await self._release.wait()


class RecordingTerminalEvents:
    """Event writer double that records completed run events."""

    def __init__(self) -> None:
        self.completed: list = []

    async def emit(self, session_id, event_type, data) -> str:
        if event_type == "run.completed":
            self.completed.append(data)
        return ""


class TestCollaborationRuntime:
    @pytest.mark.asyncio
    async def test_teammate_runs_on_independent_context_and_does_not_enter_main_registry(
        self,
    ) -> None:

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
        snapshot = await graph.aget_state(
            {"configurable": {"thread_id": f"teammate:{teammate_id}"}}
        )
        assert snapshot.values["actor_id"] == f"teammate:{teammate_id}"
        assert snapshot.values["actor_kind"] == "teammate"
        assert set(snapshot.values["allowed_tools"]) == {
            "search_compounds",
            "suggest_teammate",
            "create_team_task",
            "update_team_task",
            "send_team_message",
            "list_team_tasks",
        }
        assert snapshot.values["messages"][0].content == "独立完成调查"
        assert snapshot.values["session_id"] == str(task_id)
        assert not snapshot.values["run_id"].startswith("main-")

    @pytest.mark.asyncio
    async def test_assigned_tool_budget_denies_further_side_effects(self) -> None:

        calls = []

        task_id = uuid4()
        teammate_id = uuid4()
        model = ScriptedToolModel(
            turns=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {"name": "search_compounds", "args": {"query": "one"}, "id": "call-1"}
                    ],
                ),
                AIMessage(
                    content="",
                    tool_calls=[
                        {"name": "search_compounds", "args": {"query": "two"}, "id": "call-2"}
                    ],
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
            model,
            tools={"search_compounds": RecordingSearchTool(calls)},
            checkpointer=InMemorySaver(),
            catalog=catalog,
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
        snapshot = await graph.aget_state(
            {"configurable": {"thread_id": f"teammate:{teammate_id}"}}
        )
        tool_messages = [
            message for message in snapshot.values["messages"] if message.type == "tool"
        ]
        assert len(calls) == 1
        assert any("TOOL_CALL_BUDGET_EXCEEDED" in message.content for message in tool_messages)

    def test_raw_archive_preserves_teammate_actor_identity(self) -> None:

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
    async def test_duplicate_teammate_run_recovers_same_checkpoint_without_second_model_turn(
        self,
    ) -> None:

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
        snapshot = await graph.aget_state(
            {"configurable": {"thread_id": f"teammate:{teammate_id}"}}
        )
        assert sum(message.type == "ai" for message in snapshot.values["messages"]) == 1

    @pytest.mark.asyncio
    async def test_postgres_checkpoint_survives_runtime_replacement_without_duplicate_model_turn(
        self,
    ) -> None:

        database = connections["default"].settings_dict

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
            await TeammateRunCoordinator(
                RunOrchestrator(replacement_graph, NullEventWriter())
            ).execute(request)
            snapshot = await replacement_graph.aget_state(
                {"configurable": {"thread_id": f"teammate:{teammate_id}"}}
            )
            ai_text = [
                message.content for message in snapshot.values["messages"] if message.type == "ai"
            ]
            assert ai_text == ["持久结论"]
        finally:
            await pool.close()

    @pytest.mark.asyncio
    async def test_busy_teammate_http_run_is_retryable_instead_of_falsely_accepted(self) -> None:

        application = RuntimeApplication(
            Settings.from_env(
                {
                    "INTERNAL_JWT_SECRET": os.environ["INTERNAL_JWT_SECRET"],
                    "ALLOW_DEV_DEFAULTS": "true",
                    "LLM_PROVIDER": "scripted",
                }
            )
        )
        release = asyncio.Event()

        application._teammates = BusyTeammateCoordinator(release)
        request = TeammateRunRequest(
            research_task_id=uuid4(),
            teammate_id=uuid4(),
            actor_id="",
            tenant_id=uuid4(),
            user_id=uuid4(),
            role="member",
            name="调查员",
            task="忙碌期间保留消息",
            tools=[],
            context_refs=[],
            budget=TeammateBudget(max_tool_calls=1, timeout_seconds=30),
            run_id="busy-run-1",
            request_id="busy-request-1",
        ).model_copy(update={"actor_id": ""})
        request.actor_id = f"teammate:{request.teammate_id}"
        token = InternalToken.issue(
            secret=os.environ["INTERNAL_JWT_SECRET"],
            tenant_id=str(request.tenant_id),
            user_id=str(request.user_id),
            request_id=request.request_id,
            scope="runtime:teammate",
            role=request.role,
            actor_kind="teammate",
            actor_id=request.actor_id,
            allowed_tools=[],
            teammate_id=str(request.teammate_id),
            session_id=str(request.research_task_id),
        )
        url = (
            f"/internal/research-tasks/{request.research_task_id}"
            f"/teammates/{request.teammate_id}/runs"
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=application.app), base_url="http://runtime"
        ) as client:
            headers = {"Authorization": f"Bearer {token}"}
            first = await client.post(url, json=request.model_dump(mode="json"), headers=headers)
            assert first.status_code == 202
            busy = request.model_copy(
                update={"run_id": "busy-run-2", "request_id": "busy-request-2"}
            )
            response = await client.post(url, json=busy.model_dump(mode="json"), headers=headers)
            assert response.status_code == 409
        release.set()
        await application._teammate_runs.aclose()

    @pytest.mark.asyncio
    async def test_completed_teammate_accepts_a_new_board_task_without_repeating_old_input(
        self,
    ) -> None:

        model = ScriptedToolModel(
            turns=[AIMessage(content="初始化完成"), AIMessage(content="看板任务完成")]
        )
        graph = ReActGraph(model, checkpointer=InMemorySaver()).compile()
        coordinator = TeammateRunCoordinator(RunOrchestrator(graph, NullEventWriter()))
        teammate_id = uuid4()
        request = TeammateRunRequest(
            research_task_id=uuid4(),
            teammate_id=teammate_id,
            actor_id=f"teammate:{teammate_id}",
            tenant_id=uuid4(),
            user_id=uuid4(),
            role="member",
            name="调查员",
            task="等待看板任务",
            tools=[],
            context_refs=[],
            budget=TeammateBudget(max_tool_calls=1, timeout_seconds=30),
            run_id="initial-run",
            request_id="initial-request",
        )
        await coordinator.execute(request)
        board_request = request.model_copy(
            update={
                "task": "真实看板任务\n\n完成调查",
                "team_task_id": uuid4(),
                "run_id": "board-run",
                "request_id": "board-request",
            }
        )
        await coordinator.execute(board_request)
        await coordinator.execute(board_request)
        snapshot = await graph.aget_state(
            {"configurable": {"thread_id": f"teammate:{teammate_id}"}}
        )
        assert [
            message.content for message in snapshot.values["messages"] if message.type == "ai"
        ] == [
            "初始化完成",
            "看板任务完成",
        ]

    @pytest.mark.asyncio
    async def test_completed_teammate_processes_a_direct_message_once_on_its_checkpoint(
        self,
    ) -> None:

        model = ScriptedToolModel(
            turns=[AIMessage(content="初始化完成"), AIMessage(content="直接消息已处理")]
        )
        graph = ReActGraph(model, checkpointer=InMemorySaver()).compile()
        coordinator = TeammateRunCoordinator(RunOrchestrator(graph, NullEventWriter()))
        teammate_id = uuid4()
        task_id = uuid4()
        actor_id = f"teammate:{teammate_id}"
        request = TeammateRunRequest(
            research_task_id=task_id,
            teammate_id=teammate_id,
            actor_id=actor_id,
            tenant_id=uuid4(),
            user_id=uuid4(),
            role="member",
            name="调查员",
            task="等待看板任务",
            tools=[],
            context_refs=[],
            budget=TeammateBudget(max_tool_calls=1, timeout_seconds=30),
            run_id="initial-run",
            request_id="initial-request",
        )
        await coordinator.execute(request)
        board_task_id = uuid4()
        message_request = request.model_copy(
            update={
                "task": "调查任务\n\n围绕任务回复定向消息",
                "run_id": "message-run",
                "request_id": "message-request",
                "mailbox_messages": [
                    TeamMessageView(
                        id=uuid4(),
                        research_task_id=task_id,
                        task_id=board_task_id,
                        sender_actor_id="teammate:sender",
                        recipient_actor_id=actor_id,
                        content="请回复你的调查结论",
                        causal_id=str(board_task_id),
                        correlation_id=str(board_task_id),
                        created_at="2026-01-01T00:00:00Z",
                    )
                ],
            }
        )
        await coordinator.execute(message_request)
        await coordinator.execute(message_request)
        snapshot = await graph.aget_state(
            {"configurable": {"thread_id": f"teammate:{teammate_id}"}}
        )
        assert [
            message.content for message in snapshot.values["messages"] if message.type == "ai"
        ] == [
            "初始化完成",
            "直接消息已处理",
        ]

    @pytest.mark.asyncio
    async def test_duplicate_teammate_input_does_not_emit_a_second_business_terminal(self) -> None:

        events = RecordingTerminalEvents()
        model = ScriptedToolModel(
            turns=[AIMessage(content="初始化完成"), AIMessage(content="任务完成")]
        )
        graph = ReActGraph(model, checkpointer=InMemorySaver()).compile()
        coordinator = TeammateRunCoordinator(RunOrchestrator(graph, events))
        teammate_id = uuid4()
        request = TeammateRunRequest(
            research_task_id=uuid4(),
            teammate_id=teammate_id,
            actor_id=f"teammate:{teammate_id}",
            tenant_id=uuid4(),
            user_id=uuid4(),
            role="member",
            name="调查员",
            task="等待看板任务",
            tools=[],
            context_refs=[],
            budget=TeammateBudget(max_tool_calls=1, timeout_seconds=30),
            run_id="initial-run",
            request_id="initial-request",
        )
        await coordinator.execute(request)
        board_request = request.model_copy(
            update={
                "task": "看板任务\n\n完成调查",
                "team_task_id": uuid4(),
                "run_id": "board-run",
                "request_id": "board-request",
            }
        )
        await coordinator.execute(board_request)
        terminals = len(events.completed)
        await coordinator.execute(board_request)
        assert len(events.completed) == terminals
