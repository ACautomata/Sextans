from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from adapter.db.event_repository import DjangoEventRepository
from adapter.db.session.models import Session as SessionRow
from adapter.db.session.models import ToolCall as ToolCallRow
from adapter.events.consumer import EventConsumer
from application.events.model import EventInput
from application.events.use_case import DispatchTaskEvents, ReceiveEvent
from asgiref.sync import sync_to_async
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from runtime.app.archive import InMemoryArchiveRecorder
from runtime.app.graph import ReActGraph
from runtime.app.llm import ScriptedToolModel
from runtime.app.mcp.client import McpServerConfig, McpTool, McpToolClient
from runtime.app.operations import InMemoryOperationStore
from runtime.app.review.policy import ReviewPolicy
from runtime.app.review.rules import DeterministicReviewRules
from runtime.app.runner import RunOrchestrator
from runtime.app.sandbox.invoker import SandboxBashInvoker
from runtime.app.sandbox.model import CommandLimits, CommandResult
from runtime.app.sandbox.use_case import DraftSandboxService
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.registry import SkillRegistry
from sextans.contracts import (
    OperationWakeup,
    ReviewMode,
    RunStatus,
    RuntimeMessage,
    RuntimeRunRequest,
    SSEEvent,
    SSEEventType,
    ToolResultEnvelope,
)

MCP_SECRET = "issue198-wake-mcp-secret-0123456789abcdef"


class UnusedRedisClient:
    """Placeholder so EventConsumer never opens a real Redis connection."""


class SpySandboxProvider:
    """SandboxProvider port double recording executed draft commands."""

    def __init__(self) -> None:
        self.commands: list[str] = []

    async def exec(
        self, workspace_id: str, command: str, limits: CommandLimits
    ) -> CommandResult:
        self.commands.append(command)
        return CommandResult(
            exit_code=0,
            stdout="draft-ok 42\n",
            stderr="",
            stdout_sha256="a" * 64,
            stderr_sha256="b" * 64,
            duration_ms=20,
            image_digest="sha256:" + "c" * 64,
            environment_lock_hash="d" * 64,
            runtime_version="microsandbox/0.8.7",
            limits=limits,
        )

    async def write_file(self, workspace_id: str, path: str, content: bytes) -> None:
        return None

    async def read_file(self, workspace_id: str, path: str) -> bytes:
        return b""

    async def destroy_workspace(self, workspace_id: str) -> None:
        return None


class SpyMcpTransport:
    """Scriptable transport for McpToolClient(client_factory=...)."""

    def __init__(self, handler: Any) -> None:
        self.handler = handler
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __aenter__(self) -> SpyMcpTransport:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    async def call_tool_mcp(self, name: str, args: dict[str, Any]) -> Any:
        self.calls.append((name, dict(args)))
        payload = self.handler(name, dict(args), len(self.calls))
        return SimpleNamespace(
            is_error=False,
            structured_content=payload,
            meta=None,
            content=[],
        )


class SpyMcpClientFactory:
    """McpClientFactory Protocol implementation returning SpyMcpTransport."""

    def __init__(self, transport: SpyMcpTransport) -> None:
        self.transport = transport

    def __call__(self, server: McpServerConfig, token: str) -> SpyMcpTransport:
        return self.transport


class FlowEventWriter:
    """Recording EventWriter double with session-qualified event tuples."""

    def __init__(self) -> None:
        self.events: list[tuple[str, SSEEventType, dict[str, Any]]] = []

    async def emit(self, session_id: Any, event_type: SSEEventType, data: dict[str, Any]) -> str:
        self.events.append((str(session_id), event_type, data))
        return str(len(self.events))

    def of_type(self, event_type: SSEEventType) -> list[dict[str, Any]]:
        return [data for _sid, kind, data in self.events if kind == event_type]


class RecordingRuntimeGateway:
    """AgentRuntimeGateway double capturing dispatched RuntimeRunRequest."""

    def __init__(self) -> None:
        self.requests: list[RuntimeRunRequest] = []

    def start_run(self, request: RuntimeRunRequest) -> str:
        self.requests.append(request)
        return request.run_id or "wake-run"

    def resume(self, resume: Any, idempotency_key: str) -> str:
        return idempotency_key

    def cancel(self, request: Any) -> bool:
        return False


class ProjectionBridge:
    """Applies emitted runtime SSE events through the real EventConsumer to Postgres."""

    def __init__(self) -> None:
        self.cursor = 0

    async def project_new(self, writer: FlowEventWriter, event_types: set[SSEEventType]) -> None:
        consumer = EventConsumer(group=f"issue198-{uuid4().hex[:8]}", client=UnusedRedisClient())
        slice_events = writer.events[self.cursor :]
        self.cursor = len(writer.events)
        for index, (sid, kind, data) in enumerate(slice_events):
            if kind not in event_types:
                continue
            event = SSEEvent(
                id=f"issue198-evt-{self.cursor - len(slice_events) + index}",
                type=kind,
                session_id=sid,
                data=data,
                created_at=datetime(2026, 12, 29, tzinfo=UTC),
            )
            await sync_to_async(consumer.handle_event, thread_sensitive=True)(event)


@dataclass(frozen=True)
class SolverSessionIds:
    """Identifiers for one seeded research-task session."""

    session_id: UUID
    tenant_id: UUID
    user_id: UUID
    initial_run_id: str


class SolverTransports:
    """External execution doubles (sandbox, solve_model transport, get_run_result transport)."""

    def __init__(self, solve_handler: Any, get_handler: Any | None) -> None:
        self.sandbox = SpySandboxProvider()
        self.solve = SpyMcpTransport(solve_handler)
        self.get = SpyMcpTransport(get_handler or SolverWakeWorld.default_get_result)


class SolverWakeWorld:
    """Builds the real ReAct graph + RunOrchestrator wired to spy transports."""

    def __init__(
        self,
        *,
        solve_handler: Any,
        get_handler: Any | None = None,
        turn_builder: Any | None = None,
        turns: list[AIMessage] | None = None,
        extra_tools: dict[str, Any] | None = None,
    ) -> None:
        self.ids = SolverSessionIds(uuid4(), uuid4(), uuid4(), f"run-{uuid4().hex[:10]}")
        self.writer = FlowEventWriter()
        self.operations = InMemoryOperationStore()
        self.transports = SolverTransports(solve_handler, get_handler)
        catalog = ToolCatalog.default()
        skills = SkillRegistry.default()
        model = ScriptedToolModel(turns=turns or [], turn_builder=turn_builder)
        solve_tool = self._mcp_tool("solve_model", True, self.transports.solve)
        get_tool = self._mcp_tool("get_run_result", False, self.transports.get)
        tools: dict[str, Any] = {
            "Bash": SandboxBashInvoker(DraftSandboxService(self.transports.sandbox)),
            "solve_model": solve_tool,
            "get_run_result": get_tool,
        }
        tools.update(extra_tools or {})
        policy = ReviewPolicy(DeterministicReviewRules.default(skills, catalog))
        self.graph = ReActGraph(
            model,
            tools=tools,
            checkpointer=InMemorySaver(),
            policy=policy,
            skills=skills,
            catalog=catalog,
            events=self.writer,
            operations=self.operations,
            archive=InMemoryArchiveRecorder(),
        ).compile()
        self.orchestrator = RunOrchestrator(
            self.graph,
            self.writer,
            operations=self.operations,
            archive=InMemoryArchiveRecorder(),
        )
        self.projection = ProjectionBridge()

    @property
    def session_id(self) -> UUID:
        return self.ids.session_id

    @property
    def tenant_id(self) -> UUID:
        return self.ids.tenant_id

    @property
    def user_id(self) -> UUID:
        return self.ids.user_id

    @property
    def initial_run_id(self) -> str:
        return self.ids.initial_run_id

    @property
    def sandbox(self) -> SpySandboxProvider:
        return self.transports.sandbox

    @property
    def solve_transport(self) -> SpyMcpTransport:
        return self.transports.solve

    @property
    def get_transport(self) -> SpyMcpTransport:
        return self.transports.get

    @staticmethod
    def default_get_result(name: str, args: dict[str, Any], n: int) -> dict[str, Any]:
        return ToolResultEnvelope.wrap(
            {"ok": True, "mcp_server": "numerics", "run_status": "running"}
        ).model_dump(mode="json")

    @staticmethod
    def pending_solve_payload(args: dict[str, Any], run_uuid: UUID) -> dict[str, Any]:
        return ToolResultEnvelope.wrap(
            {
                "ok": True,
                "pending": True,
                "operation_id": args["operation_id"],
                "run_id": str(run_uuid),
                "run_status": "running",
                "mcp_server": "numerics",
                "tool_name": "solve_model",
                "tool_call_id": args["tool_call_id"],
            }
        ).model_dump(mode="json")

    def _mcp_tool(
        self, name: str, side_effecting: bool, transport: SpyMcpTransport
    ) -> McpTool:
        config = McpServerConfig(
            name="numerics",
            url="http://numerics.internal:8014/mcp",
            scope="mcp:numerics",
            timeout_seconds=125.0,
            call_budget_seconds=130.0,
            max_retries=0,
        )
        client = McpToolClient(config, MCP_SECRET, client_factory=SpyMcpClientFactory(transport))
        return McpTool(client, name, side_effecting=side_effecting)

    def request(self, **overrides: Any) -> RuntimeRunRequest:
        base: dict[str, Any] = {
            "session_id": self.session_id,
            "tenant_id": self.tenant_id,
            "user_id": self.user_id,
            "session_kind": "research_task",
            "message": RuntimeMessage(
                id=uuid4(),
                seq=1,
                content=[{"type": "text", "text": "先草稿试跑再正式求解模型"}],
            ),
            "request_id": f"req-{uuid4().hex[:8]}",
            "active_skills": ["numerical_modeling"],
        }
        base.update(overrides)
        return RuntimeRunRequest(**base)

    async def seed_session_row(self, **overrides: Any) -> None:
        values: dict[str, Any] = {
            "id": self.session_id,
            "tenant_id": self.tenant_id,
            "user_id": self.user_id,
            "kind": "research_task",
            "status": "active",
            "run_state": "running",
            "active_run_id": self.initial_run_id,
            "title": "数值建模会话",
            "created_at": datetime.now(UTC),
            "updated_at": datetime.now(UTC),
        }
        values.update(overrides)
        await sync_to_async(SessionRow.objects.using("session").create)(**values)

    async def snapshot(self) -> Any:
        return await self.graph.aget_state(
            {"configurable": {"thread_id": str(self.session_id)}}
        )

    async def tool_rows(self) -> list[ToolCallRow]:
        return await sync_to_async(
            lambda: list(
                ToolCallRow.objects.using("session").filter(session_id=self.session_id)
            )
        )()

    async def session_row(self) -> SessionRow:
        return await sync_to_async(
            lambda: SessionRow.objects.using("session").get(id=self.session_id)
        )()

    async def receive_solver_completion(
        self,
        *,
        operation_id: str,
        tool_call_id: str,
        event_id: str,
        event_type: str = "mcp.operation.completed",
        output: dict[str, Any] | None,
        error: dict[str, Any] | None = None,
    ) -> None:
        repo = DjangoEventRepository()
        source = EventInput(
            research_task_id=self.session_id,
            actor_kind="main_assistant",
            actor_id="main",
            type=event_type,
            correlation_id=tool_call_id,
            causal_id=operation_id,
            event_id=event_id,
            payload={
                "operation_id": operation_id,
                "tool_call_id": tool_call_id,
                "tool_name": "solve_model",
                "output": output,
                "error": error,
            },
        )
        await sync_to_async(ReceiveEvent(repo).execute, thread_sensitive=True)(source)

    async def dispatch_and_wake(self, expected_requests: int = 1) -> RuntimeRunRequest:
        repo = DjangoEventRepository()
        gateway = RecordingRuntimeGateway()
        result = await sync_to_async(
            DispatchTaskEvents(repo, gateway).execute, thread_sensitive=True
        )(self.session_id)
        assert result.started is True
        assert len(gateway.requests) == expected_requests
        captured = gateway.requests[-1]
        await self.orchestrator.wake(captured, captured.run_id or f"wake-{uuid4().hex[:8]}")
        return captured


TOOL_PROJECTION_EVENTS = {
    SSEEventType.REVIEW_DECIDED,
    SSEEventType.TOOL_CALL_STARTED,
    SSEEventType.TOOL_CALL_COMPLETED,
}

WAIT_PROJECTION_EVENTS = TOOL_PROJECTION_EVENTS | {
    SSEEventType.OPERATION_WAITING,
    SSEEventType.OPERATION_STARTED,
    SSEEventType.SESSION_STATUS,
    SSEEventType.RUN_COMPLETED,
}


class TestSolverPendingWakeE2E:
    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    async def test_bash_smoke_then_solve_pending_then_wake_resumes_without_polling(self) -> None:
        solver_run_uuid = uuid4()
        state: dict[str, Any] = {"indexes": [], "wake_message_ok": False}

        def build_turn(messages: list[Any], index: int, session_id: str) -> AIMessage:
            state["indexes"].append(index)
            if index == 0:
                return AIMessage(
                    content="",
                    tool_calls=[
                        {"name": "Bash", "args": {"command": "python draft.py"}, "id": "call-bash"}
                    ],
                )
            if index == 1:
                tool_msgs = [m for m in messages if isinstance(m, ToolMessage)]
                assert any(m.tool_call_id == "call-bash" for m in tool_msgs)
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "solve_model",
                            "args": {
                                "code": "import json\nprint(json.dumps({'free_energy': -4.21}))",
                                "params": {"alpha": 2.0},
                                "timeout": 1,
                                "operation_id": "forged-op",
                                "tool_call_id": "forged-tc",
                            },
                            "id": "call-solve",
                        }
                    ],
                )
            assert index == 2
            state["inputs"] = [m.content for m in messages if m.type == "human"]
            tool_msgs = [m for m in messages if isinstance(m, ToolMessage)]
            wake_msgs = [m for m in tool_msgs if m.tool_call_id == "call-solve"]
            assert len(wake_msgs) == 1
            parsed = json.loads(wake_msgs[0].content)
            state["wake_message_ok"] = (
                wake_msgs[0].status == "success"
                and wake_msgs[0].name == "solve_model"
                and parsed.get("run_status") == "succeeded"
                and parsed.get("metrics") == {"free_energy": -4.21}
                and parsed.get("mcp_server") == "numerics"
                and not parsed.get("pending")
            )
            return AIMessage(content="正式求解已完成，直接引用唤醒带回的结果，无需轮询。")

        def solve_handler(name: str, args: dict[str, Any], call_number: int) -> dict[str, Any]:
            return SolverWakeWorld.pending_solve_payload(args, solver_run_uuid)

        world = SolverWakeWorld(solve_handler=solve_handler, turn_builder=build_turn)
        await world.seed_session_row()

        await world.orchestrator.run(world.request(), world.initial_run_id)

        # Turn 1 Bash -> agent -> Turn 2 solve_model pending -> WAITING (no extra model turn).
        assert state["indexes"] == [0, 1]
        assert len(world.sandbox.commands) == 1
        assert len(world.solve_transport.calls) == 1
        sent_args = world.solve_transport.calls[0][1]
        op_id = f"{world.session_id}:call-solve"
        assert sent_args["operation_id"] == op_id
        assert sent_args["tool_call_id"] == "call-solve"

        snapshot = await world.snapshot()
        assert not snapshot.interrupts
        waits = snapshot.values["pending_waits"]
        assert [w["operation_id"] for w in waits] == [op_id]
        assert waits[0]["tool_call_id"] == "call-solve"
        assert waits[0]["tool_name"] == "solve_model"
        last_run_completed = world.writer.of_type(SSEEventType.RUN_COMPLETED)[-1]
        assert last_run_completed["status"] == RunStatus.WAITING.value
        assert world.writer.of_type(SSEEventType.SESSION_STATUS)[-1]["status"] == "waiting"

        # Async projection: before consuming streams, session.tool_call has no rows yet.
        assert await world.tool_rows() == []
        await world.projection.project_new(world.writer, WAIT_PROJECTION_EVENTS)

        rows = {row.tool_call_id: row for row in await world.tool_rows()}
        assert rows["call-bash"].status == "success"
        assert rows["call-bash"].mcp_server == "sandbox-bash"
        assert rows["call-bash"].output["exploratory"] is True
        solve_row = rows["call-solve"]
        assert solve_row.status == "pending"
        assert solve_row.output is None  # D11 code fact: initial pending row output is None.
        assert solve_row.mcp_server == "numerics"
        assert not [
            c for c in world.writer.of_type(SSEEventType.TOOL_CALL_COMPLETED)
            if c["tool_call_id"] == "call-solve"
        ]

        task_row = await world.session_row()
        assert task_row.run_state == "waiting"
        assert task_row.active_run_id is None  # lease released
        assert task_row.waiting_for == [{"operation_id": op_id}]

        # Solve completes in background: numerics POSTs mcp.operation.completed to control plane.
        final_data = {
            "ok": True,
            "mcp_server": "numerics",
            "tool_name": "solve_model",
            "result_kind": "solver",
            "operation_id": op_id,
            "run_id": str(solver_run_uuid),
            "tool_call_id": "call-solve",
            "run_status": "succeeded",
            "exit_code": 0,
            "metrics": {"free_energy": -4.21},
            "params": {"alpha": 2.0},
            "duration_ms": 45000,
        }
        await world.receive_solver_completion(
            operation_id=op_id,
            tool_call_id="call-solve",
            event_id="solver-completion-1",
            output=final_data,
        )
        # Redelivering the same completion event_id is idempotent at control plane.
        await world.receive_solver_completion(
            operation_id=op_id,
            tool_call_id="call-solve",
            event_id="solver-completion-1",
            output=final_data,
        )

        for text in ["先解释误差", "再给出结论"]:
            await sync_to_async(DjangoEventRepository().receive)(
                EventInput(
                    research_task_id=world.session_id,
                    actor_kind="user",
                    actor_id=str(world.user_id),
                    type="user.message.received",
                    correlation_id=str(uuid4()),
                    payload={"content": [{"type": "text", "text": text}]},
                )
            )
        captured = await world.dispatch_and_wake()
        assert state["inputs"][-2:] == ["先解释误差", "再给出结论"]
        assert len(captured.wakeups) == 1
        wakeup = captured.wakeups[0]
        assert wakeup.operation_id == op_id
        assert wakeup.tool_call_id == "call-solve"
        assert wakeup.tool_name == "solve_model"
        assert wakeup.status == "completed"
        assert wakeup.output["metrics"] == {"free_energy": -4.21}

        # Second dispatch after completion has nothing new to schedule.
        gateway2 = RecordingRuntimeGateway()
        await sync_to_async(
            DispatchTaskEvents(DjangoEventRepository(), gateway2).execute,
            thread_sensitive=True,
        )(world.session_id)
        assert gateway2.requests == []

        # Model resumed exactly once (turn index 2), saw original tool_call_id, did not poll.
        assert state["indexes"] == [0, 1, 2]
        assert state["wake_message_ok"] is True
        assert len(world.get_transport.calls) == 0
        assert len(world.solve_transport.calls) == 1
        assert len(world.sandbox.commands) == 1

        post_snapshot = await world.snapshot()
        assert post_snapshot.values.get("pending_waits") in ([], None)
        assert not post_snapshot.interrupts
        assert post_snapshot.values["messages"][-1].content.startswith("正式求解已完成")

        # Project wake TOOL_CALL_COMPLETED into real control-plane consumer: same row closes.
        await world.projection.project_new(world.writer, TOOL_PROJECTION_EVENTS)
        all_rows = await world.tool_rows()
        solve_rows = [r for r in all_rows if r.tool_call_id == "call-solve"]
        assert len(solve_rows) == 1
        closed = solve_rows[0]
        assert closed.status == "success"
        assert closed.mcp_server == "numerics"
        assert closed.output["run_status"] == "succeeded"
        assert closed.output["metrics"]["free_energy"] == -4.21
        assert closed.duration_ms == 45000
        assert closed.review_result == "allow"
        bash_rows = [r for r in all_rows if r.tool_call_id == "call-bash"]
        assert len(bash_rows) == 1 and bash_rows[0].status == "success"

        # ToolMessage for Bash and solve each appear exactly once in final history.
        final_tool_msgs = [
            m for m in post_snapshot.values["messages"] if isinstance(m, ToolMessage)
        ]
        assert sorted(m.tool_call_id for m in final_tool_msgs) == ["call-bash", "call-solve"]


class TestSolverPartialPendingAndWakeGuards:
    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    async def test_partial_pending_and_sync_batch_wake_does_not_rerun_sync_tools(self) -> None:
        solve_run_uuid = uuid4()
        indexes: list[int] = []

        def build_turn(messages: list[Any], index: int, session_id: str) -> AIMessage:
            indexes.append(index)
            if index == 0:
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "Bash",
                            "args": {"command": "python smoke.py"},
                            "id": "call-p-bash",
                        },
                        {
                            "name": "get_run_result",
                            "args": {"run_id": "existing-run-1"},
                            "id": "call-p-get",
                        },
                        {
                            "name": "solve_model",
                            "args": {
                                "code": "print(1)",
                                "run_in_background": True,
                            },
                            "id": "call-p-solve",
                        },
                    ],
                )
            assert index == 1
            solve_tool_msgs = [
                m
                for m in messages
                if isinstance(m, ToolMessage) and m.tool_call_id == "call-p-solve"
            ]
            assert len(solve_tool_msgs) == 1
            assert json.loads(solve_tool_msgs[0].content)["run_status"] == "succeeded"
            return AIMessage(content="后台正式计算结果已带回。")

        def solve_handler(name: str, args: dict[str, Any], n: int) -> dict[str, Any]:
            return SolverWakeWorld.pending_solve_payload(args, solve_run_uuid)

        def get_handler(name: str, args: dict[str, Any], n: int) -> dict[str, Any]:
            return ToolResultEnvelope.wrap(
                {
                    "ok": True,
                    "mcp_server": "numerics",
                    "tool_name": "get_run_result",
                    "run_id": args["run_id"],
                    "run_status": "running",
                }
            ).model_dump(mode="json")

        world = SolverWakeWorld(
            solve_handler=solve_handler,
            get_handler=get_handler,
            turn_builder=build_turn,
        )
        await world.seed_session_row()
        await world.orchestrator.run(world.request(), world.initial_run_id)

        assert indexes == [0]
        assert len(world.sandbox.commands) == 1
        assert len(world.get_transport.calls) == 1
        assert len(world.solve_transport.calls) == 1
        # get_run_result receives runtime tool_call_id override.
        assert world.get_transport.calls[0][1]["tool_call_id"] == "call-p-get"

        snapshot = await world.snapshot()
        waits = snapshot.values["pending_waits"]
        op_id = f"{world.session_id}:call-p-solve"
        assert len(waits) == 1
        assert waits[0]["tool_call_id"] == "call-p-solve"
        assert waits[0]["operation_id"] == op_id

        initial_completed_ids = sorted(
            c["tool_call_id"]
            for c in world.writer.of_type(SSEEventType.TOOL_CALL_COMPLETED)
        )
        assert initial_completed_ids == ["call-p-bash", "call-p-get"]

        await world.projection.project_new(world.writer, WAIT_PROJECTION_EVENTS)
        rows_before = {
            r.tool_call_id: r for r in await world.tool_rows()
        }
        assert rows_before["call-p-solve"].status == "pending"
        assert rows_before["call-p-get"].status == "success"
        assert rows_before["call-p-bash"].status == "success"

        final_data = {
            "ok": True,
            "mcp_server": "numerics",
            "tool_name": "solve_model",
            "operation_id": op_id,
            "run_id": str(solve_run_uuid),
            "tool_call_id": "call-p-solve",
            "run_status": "succeeded",
            "metrics": {"gap": 2.5},
            "params": {},
        }
        await world.receive_solver_completion(
            operation_id=op_id,
            tool_call_id="call-p-solve",
            event_id="partial-completion-1",
            output=final_data,
        )
        await world.dispatch_and_wake()

        # Sync Bash and get_run_result were NOT re-run; solve_model was NOT re-invoked.
        assert len(world.sandbox.commands) == 1
        assert len(world.get_transport.calls) == 1
        assert len(world.solve_transport.calls) == 1
        assert indexes == [0, 1]

        completed = world.writer.of_type(SSEEventType.TOOL_CALL_COMPLETED)
        assert len(completed) == 3  # only one new completion (for solve_model) on wake.
        wake_completed = completed[-1]
        assert wake_completed["tool_call_id"] == "call-p-solve"
        assert wake_completed["status"] == "success"

        await world.projection.project_new(world.writer, TOOL_PROJECTION_EVENTS)
        final_rows = {
            r.tool_call_id: r for r in await world.tool_rows()
        }
        assert len(final_rows) == 3
        assert final_rows["call-p-solve"].status == "success"
        assert final_rows["call-p-solve"].output["run_status"] == "succeeded"
        assert final_rows["call-p-solve"].mcp_server == "numerics"

        post_snapshot = await world.snapshot()
        all_tool_msgs = [
            m for m in post_snapshot.values["messages"] if isinstance(m, ToolMessage)
        ]
        assert sorted(m.tool_call_id for m in all_tool_msgs) == [
            "call-p-bash",
            "call-p-get",
            "call-p-solve",
        ]

    async def test_wake_emits_tool_call_completed_only_for_solve_model(self) -> None:
        def solve_handler(name: str, args: dict[str, Any], n: int) -> dict[str, Any]:
            return SolverWakeWorld.pending_solve_payload(args, uuid4())

        world = SolverWakeWorld(
            solve_handler=solve_handler,
            turns=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "solve_model",
                            "args": {"code": "print(1)"},
                            "id": "call-only-solve",
                        }
                    ],
                ),
                AIMessage(content="两个异步工具都已返回"),
            ],
        )
        await world.orchestrator.run(world.request(), world.initial_run_id)
        snapshot = await world.snapshot()
        solve_wait = snapshot.values["pending_waits"][0]
        op_id = solve_wait["operation_id"]
        other_op = "other-async-op"

        # Add an unrelated non-solve pending wait to checkpoint (existing platform generic wait).
        await world.graph.aupdate_state(
            {"configurable": {"thread_id": str(world.session_id)}},
            {
                "pending_waits": [
                    solve_wait,
                    {
                        "operation_id": other_op,
                        "tool_call_id": "call-other-async",
                        "tool_name": "compute_properties",
                        "correlation_id": "call-other-async",
                    },
                ]
            },
            as_node="tools",
        )
        base_req = world.request()
        wake_request = base_req.model_copy(
            update={
                "message": None,
                "wakeups": [
                    OperationWakeup(
                        event_id="w-solve",
                        operation_id=op_id,
                        tool_call_id=solve_wait["tool_call_id"],
                        tool_name="solve_model",
                        correlation_id=solve_wait["tool_call_id"],
                        status="completed",
                        output={
                            "ok": True,
                            "mcp_server": "numerics",
                            "run_status": "succeeded",
                            "duration_ms": -5,
                        },
                    ),
                    OperationWakeup(
                        event_id="w-other",
                        operation_id=other_op,
                        tool_call_id="call-other-async",
                        tool_name="compute_properties",
                        correlation_id="call-other-async",
                        status="completed",
                        output={"ok": True, "mcp_server": "properties"},
                    ),
                ],
            }
        )
        await world.orchestrator.wake(wake_request, "wake-mixed-tools")

        completed = world.writer.of_type(SSEEventType.TOOL_CALL_COMPLETED)
        assert len(completed) == 1
        assert completed[0]["tool_call_id"] == solve_wait["tool_call_id"]
        assert completed[0]["tool_name"] == "solve_model"
        assert completed[0]["status"] == "success"
        assert completed[0]["duration_ms"] == 0  # negative duration normalized to 0

        post = await world.snapshot()
        tool_ids = [
            m.tool_call_id for m in post.values["messages"] if isinstance(m, ToolMessage)
        ]
        assert sorted(tool_ids) == sorted([solve_wait["tool_call_id"], "call-other-async"])

    @pytest.mark.parametrize(
        ("case", "event_type", "run_status", "expected_tool_status", "expected_run_status"),
        [
            (
                "domain_failed",
                "mcp.operation.completed",
                "failed",
                "success",
                "failed",
            ),
            (
                "domain_timeout",
                "mcp.operation.completed",
                "timeout",
                "success",
                "timeout",
            ),
            (
                "op_failed",
                "mcp.operation.failed",
                None,
                "error",
                None,
            ),
        ],
    )
    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    async def test_wake_domain_failed_timeout_vs_operation_failure(
        self,
        case: str,
        event_type: str,
        run_status: str | None,
        expected_tool_status: str,
        expected_run_status: str | None,
    ) -> None:
        def solve_handler(name: str, args: dict[str, Any], n: int) -> dict[str, Any]:
            return SolverWakeWorld.pending_solve_payload(args, uuid4())

        world = SolverWakeWorld(
            solve_handler=solve_handler,
            turns=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "solve_model",
                            "args": {"code": "print(1)"},
                            "id": f"call-{case}",
                        }
                    ],
                ),
                AIMessage(content="已收到后台终态通知并继续处理。"),
            ],
        )
        await world.seed_session_row()
        await world.orchestrator.run(world.request(), world.initial_run_id)
        op_id = f"{world.session_id}:call-{case}"
        tool_call_id = f"call-{case}"

        await world.projection.project_new(world.writer, WAIT_PROJECTION_EVENTS)
        before = [
            r for r in await world.tool_rows() if r.tool_call_id == tool_call_id
        ][0]
        assert before.status == "pending" and before.output is None

        error = (
            {"code": "UPSTREAM_UNAVAILABLE", "message": "后台计算服务连接中断"}
            if event_type == "mcp.operation.failed"
            else None
        )
        output = (
            None
            if error is not None
            else {
                "ok": True,
                "mcp_server": "numerics",
                "tool_name": "solve_model",
                "operation_id": op_id,
                "run_id": str(uuid4()),
                "tool_call_id": tool_call_id,
                "run_status": run_status,
                "error_message": "未收敛" if run_status == "failed" else None,
            }
        )
        await world.receive_solver_completion(
            operation_id=op_id,
            tool_call_id=tool_call_id,
            event_id=f"evt-{case}",
            event_type=event_type,
            output=output,
            error=error,
        )
        await world.dispatch_and_wake()

        completed = [
            c for c in world.writer.of_type(SSEEventType.TOOL_CALL_COMPLETED)
            if c["tool_call_id"] == tool_call_id
        ]
        assert len(completed) == 1
        assert completed[0]["status"] == expected_tool_status
        assert completed[0]["review_result"] == "allow"
        assert completed[0]["duration_ms"] == 0
        if error is not None:
            assert completed[0]["error"] == error
        else:
            assert completed[0]["output"]["run_status"] == expected_run_status

        await world.projection.project_new(world.writer, TOOL_PROJECTION_EVENTS)
        rows = [r for r in await world.tool_rows() if r.tool_call_id == tool_call_id]
        assert len(rows) == 1
        row = rows[0]
        assert row.status == expected_tool_status
        assert row.mcp_server == "numerics"
        if expected_run_status is not None:
            assert row.output["run_status"] == expected_run_status
        else:
            assert row.error == error

        snapshot = await world.snapshot()
        tool_msgs = [m for m in snapshot.values["messages"] if isinstance(m, ToolMessage)]
        assert tool_msgs[-1].tool_call_id == tool_call_id
        assert tool_msgs[-1].status == expected_tool_status

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    async def test_wake_during_human_interrupt_gate_keeps_gate_and_emits_no_tool_completed(
        self,
    ) -> None:
        def solve_handler(name: str, args: dict[str, Any], n: int) -> dict[str, Any]:
            return SolverWakeWorld.pending_solve_payload(args, uuid4())

        world = SolverWakeWorld(
            solve_handler=solve_handler,
            turns=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "Bash",
                            "args": {"command": "python draft.py"},
                            "id": "call-gated-bash",
                        }
                    ],
                ),
                AIMessage(content="人工门放行后继续"),
            ],
        )
        await world.seed_session_row()
        request = world.request(review_mode=ReviewMode.MANUAL)
        await world.orchestrator.run(request, world.initial_run_id)

        before = await world.snapshot()
        assert before.interrupts  # human gate interrupt is active
        assert len(world.sandbox.commands) == 0  # gated Bash has not executed yet

        wakeup = OperationWakeup(
            event_id="w-during-gate",
            operation_id="op-during-gate",
            tool_call_id="call-unrelated-solve",
            tool_name="solve_model",
            correlation_id="call-unrelated-solve",
            status="completed",
            output={"ok": True, "mcp_server": "numerics", "run_status": "succeeded"},
        )
        wake_request = request.model_copy(update={"message": None, "wakeups": [wakeup]})
        await world.orchestrator.wake(wake_request, "wake-while-interrupted")

        after = await world.snapshot()
        assert after.interrupts
        assert world.writer.of_type(SSEEventType.TOOL_CALL_COMPLETED) == []
        assert len(world.sandbox.commands) == 0
        assert len(world.solve_transport.calls) == 0
