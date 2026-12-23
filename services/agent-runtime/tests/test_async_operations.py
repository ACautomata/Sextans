from __future__ import annotations

from uuid import uuid4

from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from runtime_app.graph import ReActGraph
from runtime_app.llm import ScriptedToolModel
from runtime_app.operations import InMemoryOperationStore, Operation
from runtime_app.runner import RunOrchestrator
from runtime_app.skills.catalog import ToolCatalog, ToolDefinition
from sextans_contracts import OperationWakeup, RuntimeMessage, RuntimeRunRequest, SSEEventType


class RecordingEvents:
    def __init__(self) -> None:
        self.events = []

    async def emit(self, session_id, event_type, data) -> str:
        self.events.append((event_type, data))
        return str(len(self.events))


class OperationTool:
    async def invoke(self, args, context):
        return {
            "ok": True,
            "pending": True,
            "operation_id": "operation-1",
            "correlation_id": "call-1",
        }


async def test_async_tool_persists_wait_ends_turn_and_completion_resumes() -> None:
    request = RuntimeRunRequest(
        session_id=uuid4(),
        tenant_id=uuid4(),
        user_id=uuid4(),
        session_kind="research_task",
        message=RuntimeMessage(id=uuid4(), seq=1, content=[{"type": "text", "text": "异步核验"}]),
        request_id="request-1",
        active_skills=["molecule_screening"],
    )
    model = ScriptedToolModel(
        turns=[
            AIMessage(
                content="", tool_calls=[{"name": "compute_properties", "args": {}, "id": "call-1"}]
            ),
            AIMessage(content="异步核验结果已恢复。"),
        ]
    )
    events = RecordingEvents()
    operations = InMemoryOperationStore()
    graph = ReActGraph(
        model,
        tools={"compute_properties": OperationTool()},
        checkpointer=InMemorySaver(),
        events=events,
        operations=operations,
        catalog=ToolCatalog(
            [ToolDefinition("compute_properties", "properties", {"type": "object"})]
        ),
    ).compile()
    orchestrator = RunOrchestrator(graph, events, operations=operations)

    await orchestrator.run(request, "run-1")

    assert [
        data["status"] for kind, data in events.events if kind == SSEEventType.SESSION_STATUS
    ] == ["running", "waiting"]
    assert not [1 for kind, _ in events.events if kind == SSEEventType.MESSAGE_COMPLETED]
    wait = operations.get_by_tool_call("call-1")
    assert wait is not None and wait.status == "pending"
    completed = Operation(
        operation_id="operation-1",
        session_id=request.session_id,
        tool_call_id="call-1",
        tool_name="compute_properties",
        correlation_id="call-1",
        idempotency_key="call-1",
        status="completed",
        output={"ok": True, "value": 42},
    )
    duplicate = await orchestrator.complete_operation(request.session_id, completed)
    repeated = await orchestrator.complete_operation(request.session_id, completed)

    assert duplicate is True and repeated is False
    assert operations.invocation_count == 0
    wakeup = next(data for kind, data in events.events if kind == SSEEventType.OPERATION_COMPLETED)
    assert wakeup["operation_id"] == "operation-1"
    assert wakeup["run_id"] == "run-1"
    completed_message = next(
        data for kind, data in events.events if kind == SSEEventType.MESSAGE_COMPLETED
    )
    assert completed_message["content"][0]["text"] == "异步核验结果已恢复。"


async def test_repeated_async_tool_call_recovers_result_without_reinvocation() -> None:
    store = InMemoryOperationStore()
    await store.start(
        Operation(
            operation_id="operation-9",
            session_id=uuid4(),
            tool_call_id="call-9",
            tool_name="compute_properties",
            correlation_id="call-9",
            idempotency_key="call-9",
            status="completed",
            output={"ok": True, "answer": "saved"},
        )
    )

    class RepeatTool:
        def __init__(self):
            self.calls = 0

        async def invoke(self, args, context):
            self.calls += 1
            return {
                "ok": True,
                "pending": True,
                "operation_id": "operation-9",
                "correlation_id": "call-9",
            }

    repeat = RepeatTool()

    model = ScriptedToolModel(
        turns=[
            AIMessage(
                content="", tool_calls=[{"name": "compute_properties", "args": {}, "id": "call-9"}]
            ),
            AIMessage(content="完成"),
        ]
    )
    request = RuntimeRunRequest(
        session_id=uuid4(),
        tenant_id=uuid4(),
        user_id=uuid4(),
        session_kind="research_task",
        message=RuntimeMessage(id=uuid4(), seq=1, content=[{"type": "text", "text": "继续"}]),
        request_id="request-2",
        active_skills=["molecule_screening"],
    )
    events = RecordingEvents()
    graph = ReActGraph(
        model,
        tools={"compute_properties": repeat},
        checkpointer=InMemorySaver(),
        events=events,
        operations=store,
        catalog=ToolCatalog(
            [ToolDefinition("compute_properties", "properties", {"type": "object"})]
        ),
    ).compile()
    orchestrator = RunOrchestrator(graph, events, operations=store)

    await orchestrator.run(request, "run-recovered")

    assert repeat.calls == 0
    tool = next(data for kind, data in events.events if kind == SSEEventType.TOOL_CALL_COMPLETED)
    assert tool["output"]["answer"] == "saved"
    assert not [
        1
        for kind, data in events.events
        if kind == SSEEventType.SESSION_STATUS and data["status"] == "waiting"
    ]


async def test_postgres_operation_store_dedupes_start_and_completion() -> None:
    import os
    from dataclasses import replace
    from uuid import uuid4

    import psycopg
    from psycopg.rows import dict_row
    from psycopg.conninfo import make_conninfo
    from psycopg_pool import AsyncConnectionPool

    from runtime_app.postgres_operations import PostgresOperationStore

    database = os.environ.get("POSTGRES_DB", "sextans")
    host = os.environ.get("POSTGRES_HOST", "localhost")
    user = os.environ.get("POSTGRES_USER", "postgres")
    password = os.environ.get("POSTGRES_PASSWORD", "postgres")
    port = os.environ.get("POSTGRES_PORT", "5432")
    schema = f"operation_test_{uuid4().hex}"
    conninfo = f"host={host} port={port} dbname={database} user={user} password={password}"
    async with await psycopg.AsyncConnection.connect(conninfo, autocommit=True) as connection:
        await connection.execute(f'CREATE SCHEMA "{schema}"')
    pool = AsyncConnectionPool(
        conninfo=make_conninfo(conninfo, options=f"-c search_path={schema}"),
        open=False,
        kwargs={"autocommit": True, "row_factory": dict_row},
    )
    await pool.open()
    try:
        store = PostgresOperationStore(pool)
        await store.setup()
        pending = Operation(
            operation_id="pg-operation",
            session_id=uuid4(),
            tool_call_id="pg-call",
            tool_name="compute_properties",
            correlation_id="pg-call",
            idempotency_key="pg-call",
            status="pending",
            run_id="pg-run",
        )
        assert await store.start(pending) == pending
        duplicate_start = replace(pending, operation_id="different-operation")
        assert (await store.start(duplicate_start)).operation_id == "pg-operation"
        completed = replace(pending, status="completed", output={"ok": True, "value": 42})
        assert await store.complete(completed, "pg-event") is True
        assert await store.complete(completed, "pg-event") is False
        assert await store.complete(completed, "new-event-for-terminal-operation") is False
        async with pool.connection() as connection:
            receipts = await (
                await connection.execute("SELECT count(*) AS count FROM operation_event_receipt")
            ).fetchone()
        assert receipts["count"] == 1
        recovered = await store.get_by_tool_call_async("pg-call")
        assert recovered is not None
        assert recovered.status == "completed"
        assert recovered.output["value"] == 42
        assert (await store.pending_for_session(pending.session_id))[0].terminal
    finally:
        await pool.close()
        async with await psycopg.AsyncConnection.connect(conninfo, autocommit=True) as connection:
            await connection.execute(f'DROP SCHEMA "{schema}" CASCADE')


async def test_http_operation_event_publisher_sends_authenticated_unified_envelope() -> None:
    from uuid import uuid4

    import httpx
    from sextans_common import InternalToken

    from runtime_app.operation_events import HttpOperationEventPublisher

    received = []

    async def deliver(request: httpx.Request) -> httpx.Response:
        received.append(request)
        return httpx.Response(202, json={"receipt": {"sequence": 1}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(deliver))
    publisher = HttpOperationEventPublisher("http://control-plane", "s" * 32, client=client)
    operation = Operation(
        operation_id="operation-http",
        session_id=uuid4(),
        tool_call_id="call-http",
        tool_name="compute_properties",
        correlation_id="call-http",
        idempotency_key="call-http",
        status="completed",
        output={"ok": True},
        run_id="run-http",
    )
    await publisher.publish(
        operation, tenant_id="tenant", user_id="mcp", event_id="completion-http"
    )
    await client.aclose()
    request = received[0]
    assert request.url.path == f"/internal/research-tasks/{operation.session_id}/events"
    import json

    event = json.loads(request.content)
    assert event["event_id"] == "completion-http"
    assert event["type"] == "mcp.operation.completed"
    assert event["payload"]["run_id"] == "run-http"
    claims = InternalToken.verify(
        request.headers["authorization"].removeprefix("Bearer "),
        secret="s" * 32,
        required_scope="research_task:event",
    )
    assert claims["request_id"] == "completion-http"


async def test_unrelated_completion_cannot_clear_another_operations_wait() -> None:
    request = RuntimeRunRequest(
        session_id=uuid4(),
        tenant_id=uuid4(),
        user_id=uuid4(),
        session_kind="research_task",
        message=RuntimeMessage(id=uuid4(), seq=1, content=[{"type": "text", "text": "异步核验"}]),
        request_id="request-partial",
        active_skills=["molecule_screening"],
    )
    model = ScriptedToolModel(
        turns=[
            AIMessage(
                content="", tool_calls=[{"name": "compute_properties", "args": {}, "id": "call-1"}]
            ),
            AIMessage(content="应当尚未回复"),
        ]
    )
    events = RecordingEvents()
    operations = InMemoryOperationStore()
    graph = ReActGraph(
        model,
        tools={"compute_properties": OperationTool()},
        checkpointer=InMemorySaver(),
        events=events,
        operations=operations,
        catalog=ToolCatalog(
            [ToolDefinition("compute_properties", "properties", {"type": "object"})]
        ),
    ).compile()
    orchestrator = RunOrchestrator(graph, events, operations=operations)
    await orchestrator.run(request, "run-partial")
    unrelated = OperationWakeup(
        event_id="unrelated-event",
        operation_id="other-operation",
        tool_call_id="other-call",
        tool_name="compute_properties",
        correlation_id="other-call",
        status="completed",
        output={"ok": True},
    )
    wakeup_request = request.model_copy(update={"message": None, "wakeups": [unrelated]})
    await orchestrator.wake(wakeup_request, "wake-unrelated")
    assert not [1 for kind, _ in events.events if kind == SSEEventType.MESSAGE_COMPLETED]
    assert operations.get_by_tool_call("call-1").status == "pending"
    snapshot = await graph.aget_state({"configurable": {"thread_id": str(request.session_id)}})
    assert [item["operation_id"] for item in snapshot.values["pending_waits"]] == ["operation-1"]
