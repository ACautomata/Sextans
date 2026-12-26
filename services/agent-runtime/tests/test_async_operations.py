from __future__ import annotations

import asyncio
from dataclasses import replace
from uuid import UUID, uuid4

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from runtime_app.graph import ReActGraph
from runtime_app.llm import ScriptedToolModel
from runtime_app.operation_events import DurableOperationDelivery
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
    session_id = uuid4()
    input_id = uuid4()
    store = InMemoryOperationStore()
    await store.start(
        Operation(
            operation_id="operation-9",
            session_id=session_id,
            tool_call_id="call-9",
            tool_name="compute_properties",
            correlation_id="call-9",
            idempotency_key="call-9",
            status="completed",
            output={"ok": True, "answer": "saved"},
            work_id=str(input_id),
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
        session_id=session_id,
        tenant_id=uuid4(),
        user_id=uuid4(),
        session_kind="research_task",
        message=RuntimeMessage(id=input_id, seq=1, content=[{"type": "text", "text": "继续"}]),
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
    from psycopg.conninfo import make_conninfo
    from psycopg.rows import dict_row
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
        reused_operation = replace(
            pending, tool_call_id="different-call", idempotency_key="different-call"
        )
        assert (await store.start(reused_operation)).tool_call_id == "pg-call"
        completed = replace(pending, status="completed", output={"ok": True, "value": 42})
        assert await store.complete(completed, "pg-event") is True
        assert await store.complete(completed, "pg-event") is False
        assert await store.complete(completed, "new-event-for-terminal-operation") is False
        async with pool.connection() as connection:
            receipts = await (
                await connection.execute("SELECT count(*) AS count FROM operation_event_receipt")
            ).fetchone()
        assert receipts["count"] == 1
        foreign = replace(pending, session_id=uuid4(), operation_id="foreign-session")
        accepted_foreign = await store.start(foreign)
        assert accepted_foreign == foreign
        assert (await store.get_async("foreign-session")).session_id == foreign.session_id
        assert (await store.get_async("pg-operation")).session_id == pending.session_id
        recovered = await store.get_by_tool_call_async("pg-call")
        assert recovered is not None
        assert recovered.status == "completed"
        assert recovered.output["value"] == 42
        assert (await store.pending_for_session(pending.session_id))[0].terminal
        assert await store.claim_delivery("pg-operation", "delivery-first") is True
        assert await store.claim_delivery("pg-operation", "delivery-second") is False
        await store.release_delivery("delivery-first")
        assert await store.claim_delivery("pg-operation", "delivery-second") is True
        await store.mark_delivery("delivery-second", "pg-event")
        assert await store.claim_delivery("pg-operation", "delivery-third") is False
        fast = replace(
            pending,
            operation_id="pg-fast-operation",
            tool_call_id="pg-fast-call",
            idempotency_key="pg-fast-call",
            correlation_id="pg-fast-call",
            status="completed",
            output={"ok": True, "answer": 42},
        )
        assert (await store.start(fast)).status == "completed"
        accepted = await store.start(replace(fast, status="pending", output=None))
        assert accepted.status == "completed"
        assert accepted.output == {"ok": True, "answer": 42}
        internal = replace(
            pending,
            operation_id="pg-internal-operation",
            tool_call_id="pg-adopt-call",
            idempotency_key="pg-adopt-call",
            correlation_id="pg-adopt-call",
            status="pending",
        )
        await store.start(internal)
        await store.complete(replace(internal, status="indeterminate"), "pg-adopt-attempt")
        await store.claim_delivery(internal.operation_id, "pg-adopt-delivery")
        await store.mark_delivery("pg-adopt-delivery", "pg-adopt-attempt")
        external = replace(internal, operation_id="pg-external-operation")
        adopted = await store.adopt_pending(external, previous_id=internal.operation_id)
        assert adopted.operation_id == "pg-external-operation"
        # Acceptance is a known non-terminal state, not the unknown-outcome
        # placeholder that preceded the MCP call.
        assert adopted.status == "pending"
        async with pool.connection() as connection:
            receipts = await (
                await connection.execute(
                    "SELECT operation_id FROM operation_event_receipt "
                    "WHERE event_id='pg-adopt-attempt'"
                )
            ).fetchone()
            lease = await (
                await connection.execute(
                    "SELECT operation_id, delivered_at FROM operation_delivery_receipt "
                    "WHERE receipt_id='pg-adopt-delivery'"
                )
            ).fetchone()
        assert receipts["operation_id"] == "pg-external-operation"
        assert lease["operation_id"] == "pg-external-operation"
        assert lease["delivered_at"] is not None
        assert await store.claim_delivery(external.operation_id, "pg-adopt-replay") is False
        # Unresolved placeholders that were never accepted remain retirable for
        # rollback compatibility, including their non-authoritative receipts.
        unresolved = replace(
            internal,
            operation_id="pg-unresolved-placeholder",
            tool_call_id="pg-unresolved-call",
            idempotency_key="pg-unresolved-call",
            correlation_id="pg-unresolved-call",
            status="indeterminate",
        )
        await store.start(unresolved)
        await store.complete(unresolved, "pg-unresolved-attempt")
        await store.retire(unresolved.operation_id)
        async with pool.connection() as connection:
            assert (
                await (
                    await connection.execute(
                        "SELECT count(*) AS count FROM mcp_operation "
                        "WHERE operation_id='pg-unresolved-placeholder'"
                    )
                ).fetchone()
            )["count"] == 0
            assert (
                await (
                    await connection.execute(
                        "SELECT count(*) AS count FROM operation_event_receipt "
                        "WHERE operation_id='pg-unresolved-placeholder'"
                    )
                ).fetchone()
            )["count"] == 0
    finally:
        await pool.close()
        async with await psycopg.AsyncConnection.connect(conninfo, autocommit=True) as connection:
            await connection.execute(f'DROP SCHEMA "{schema}" CASCADE')


async def test_postgres_operation_setup_upgrades_legacy_schema_concurrently() -> None:
    import os
    from uuid import uuid4

    import psycopg
    from psycopg.conninfo import make_conninfo
    from psycopg.rows import dict_row
    from psycopg_pool import AsyncConnectionPool
    from runtime_app.postgres_operations import PostgresOperationStore

    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    database = os.environ.get("POSTGRES_DB", "sextans")
    user = os.environ.get("POSTGRES_USER", "postgres")
    password = os.environ.get("POSTGRES_PASSWORD", "postgres")
    conninfo = f"host={host} port={port} dbname={database} user={user} password={password}"
    schema = f"operation_upgrade_{uuid4().hex}"
    async with await psycopg.AsyncConnection.connect(conninfo, autocommit=True) as connection:
        await connection.execute(f'CREATE SCHEMA "{schema}"')
        await connection.execute(f'''
            CREATE TABLE "{schema}".mcp_operation (
                operation_id TEXT PRIMARY KEY,
                session_id UUID NOT NULL,
                tool_call_id TEXT NOT NULL UNIQUE,
                tool_name TEXT NOT NULL,
                correlation_id TEXT NOT NULL,
                idempotency_key TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL,
                output JSONB,
                error JSONB,
                run_id TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        ''')
    pool = AsyncConnectionPool(
        conninfo=make_conninfo(conninfo, options=f"-c search_path={schema}"),
        open=False,
        kwargs={"autocommit": True, "row_factory": dict_row},
    )
    await pool.open()
    try:
        await asyncio.gather(
            PostgresOperationStore(pool).setup(), PostgresOperationStore(pool).setup()
        )
        actor_a = Operation(
            operation_id="upgraded-a",
            session_id=uuid4(),
            tool_call_id="shared-after-upgrade",
            tool_name="search_compounds",
            correlation_id="shared-after-upgrade",
            idempotency_key="shared-after-upgrade",
            status="completed",
            output={"actor": "a"},
            run_id="run-a",
            actor_kind="teammate",
            actor_id="teammate:a",
        )
        actor_b = replace(
            actor_a,
            operation_id="upgraded-b",
            actor_id="teammate:b",
            output={"actor": "b"},
            run_id="run-b",
        )
        store = PostgresOperationStore(pool)
        assert (await store.start(actor_a)).actor_id == "teammate:a"
        assert (await store.start(actor_b)).actor_id == "teammate:b"
        async with pool.connection() as connection:
            constraints = await (
                await connection.execute("""
                    SELECT pg_get_constraintdef(oid) AS definition
                    FROM pg_constraint WHERE conrelid = 'mcp_operation'::regclass
                      AND contype = 'u'
                """)
            ).fetchall()
        assert not [
            row["definition"]
            for row in constraints
            if row["definition"] in {"UNIQUE (tool_call_id)", "UNIQUE (idempotency_key)"}
        ]
    finally:
        await pool.close()
        async with await psycopg.AsyncConnection.connect(conninfo, autocommit=True) as connection:
            await connection.execute(f'DROP SCHEMA "{schema}" CASCADE')


async def test_http_operation_event_publisher_sends_authenticated_unified_envelope() -> None:
    from uuid import uuid4

    import httpx
    from runtime_app.operation_events import HttpOperationEventPublisher
    from sextans_common import InternalToken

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
    assert [data["status"] for kind, data in events.events if kind == SSEEventType.SESSION_STATUS][
        -2:
    ] == ["waiting", "idle"]
    assert [data["status"] for kind, data in events.events if kind == SSEEventType.RUN_COMPLETED][
        -1
    ] == "completed"
    assert operations.get_by_tool_call("call-1").status == "pending"
    snapshot = await graph.aget_state({"configurable": {"thread_id": str(request.session_id)}})
    assert [item["operation_id"] for item in snapshot.values["pending_waits"]] == ["operation-1"]


async def test_new_user_message_is_not_swallowed_by_an_unmatched_wakeup() -> None:
    request = RuntimeRunRequest(
        session_id=uuid4(),
        tenant_id=uuid4(),
        user_id=uuid4(),
        session_kind="research_task",
        message=RuntimeMessage(id=uuid4(), seq=2, content=[{"type": "text", "text": "继续处理"}]),
        request_id="request-followup",
        wakeups=[
            OperationWakeup(
                event_id="stale-teammate-event",
                operation_id="completed-teammate-operation",
                tool_call_id="create-teammate",
                tool_name="create_teammate",
                correlation_id="create-teammate",
                status="completed",
                output={"teammate": {"status": "completed"}},
            )
        ],
    )
    events = RecordingEvents()
    graph = ReActGraph(
        ScriptedToolModel(turns=[AIMessage(content="主助手收到新消息")]),
        tools={},
        checkpointer=InMemorySaver(),
        events=events,
    ).compile()
    orchestrator = RunOrchestrator(graph, events)

    await orchestrator.wake(request, "run-followup")

    completed = next(data for kind, data in events.events if kind == SSEEventType.MESSAGE_COMPLETED)
    assert completed["content"][0]["text"] == "主助手收到新消息"


async def test_terminal_operation_recovery_replays_until_control_plane_receives_it() -> None:
    from runtime_app.main import RuntimeApplication

    app = RuntimeApplication()
    session_id = uuid4()
    operation = Operation(
        operation_id="recovery-operation",
        session_id=session_id,
        tool_call_id="recovery-call",
        tool_name="compute_properties",
        correlation_id="recovery-call",
        idempotency_key="recovery-call",
        status="completed",
        output={"ok": True, "answer": 42},
        run_id="original-run",
    )

    class Operations:
        def __init__(self):
            self.delivered = False
            self.released = 0
            self.claimed = False

        async def get_async(self, operation_id):
            return operation

        async def terminal_operations(self):
            return [operation]

        async def claim_delivery(self, operation_id, receipt_id):
            if operation_id != operation.operation_id:
                raise AssertionError("wrong operation")
            if self.delivered or self.claimed:
                return False
            self.claimed = True
            return True

        async def mark_delivery(self, receipt_id, event_id):
            self.delivered = True

        async def release_delivery(self, receipt_id):
            self.released += 1
            self.claimed = False

    class Orchestrator:
        async def checkpoint_for(self, requested_session):
            assert requested_session == session_id
            return type(
                "Snapshot",
                (),
                {
                    "values": {
                        "pending_waits": [{"operation_id": operation.operation_id}],
                        "tenant_id": str(uuid4()),
                        "user_id": str(uuid4()),
                    }
                },
            )()

    class Publisher:
        def __init__(self):
            self.events = []

        async def publish(self, _operation, **kwargs):
            self.events.append(kwargs)


    app._operations = Operations()
    app._orchestrator = Orchestrator()
    app._operation_publisher = Publisher()
    app._operation_delivery = DurableOperationDelivery(app._operations, app._operation_publisher)

    app._operations.claimed = False

    async def fail_once(_operation, **kwargs):
        raise RuntimeError("control plane unavailable")

    app._operation_publisher.publish = fail_once
    assert await app.recover_waiting_operations() == 0
    assert app._operations.released == 1
    successful_publisher = Publisher()
    app._operation_publisher.publish = successful_publisher.publish
    assert await app.recover_waiting_operations() == 1
    assert await app.recover_waiting_operations() == 0
    assert successful_publisher.events[-1]["event_id"] == "completion:recovery-operation"


async def test_terminal_operation_recovery_uses_the_waiting_teammate_checkpoint() -> None:
    from runtime_app.main import RuntimeApplication

    app = RuntimeApplication()
    session_id = uuid4()
    actor_id = f"teammate:{uuid4()}"
    operation = Operation(
        operation_id="teammate-recovery-operation",
        session_id=session_id,
        tool_call_id="teammate-recovery-call",
        tool_name="compute_properties",
        correlation_id="teammate-recovery-call",
        idempotency_key="teammate-recovery-call",
        status="completed",
        output={"ok": True, "answer": 42},
        run_id="teammate-run",
        actor_kind="teammate",
        actor_id=actor_id,
        work_id="team-task",
    )

    class Operations:
        delivered = False

        async def terminal_operations(self):
            return [operation]

        async def get_async(self, operation_id):
            return operation

        async def claim_delivery(self, operation_id, receipt_id):
            return not self.delivered

        async def mark_delivery(self, receipt_id, event_id):
            self.delivered = True

        async def release_delivery(self, receipt_id):
            raise AssertionError("successful delivery must not be released")

    class Orchestrator:
        def __init__(self, waiting):
            self.waiting = waiting
            self.requests = []

        async def checkpoint_for(self, requested_session, execution_id=None):
            self.requests.append(execution_id)
            return type(
                "Snapshot",
                (),
                {
                    "values": {
                        "pending_waits": (
                            [{"operation_id": operation.operation_id}] if self.waiting else []
                        ),
                        "tenant_id": str(uuid4()),
                        "user_id": str(uuid4()),
                    }
                },
            )()

    class Publisher:
        def __init__(self):
            self.events = []

        async def publish(self, saved, **kwargs):
            assert saved.actor_id == actor_id
            self.events.append(kwargs)

    main = Orchestrator(waiting=False)
    teammate = Orchestrator(waiting=True)
    app._operations = Operations()
    app._orchestrator = main
    app._teammates = type("Teammates", (), {"runner": teammate})()
    app._operation_publisher = Publisher()
    app._operation_delivery = DurableOperationDelivery(app._operations, app._operation_publisher)

    assert await app.recover_waiting_operations() == 1
    assert main.requests == []
    assert teammate.requests == [actor_id]


async def test_fast_terminal_delivery_survives_later_pending_registration() -> None:

    operations = InMemoryOperationStore()
    operation = Operation(
        operation_id="fast-operation",
        session_id=uuid4(),
        tool_call_id="fast-call",
        tool_name="compute_properties",
        correlation_id="fast-call",
        idempotency_key="fast-call",
        status="pending",
        run_id="fast-run",
    )

    class Publisher:
        def __init__(self):
            self.operations = []

        async def publish(self, saved, **kwargs):
            self.operations.append(saved)

    publisher = Publisher()
    delivery = DurableOperationDelivery(operations, publisher)
    assert await delivery.publish(
        operation,
        tenant_id="tenant",
        user_id="user",
        event_id="completion:fast-operation",
        status="completed",
        output={"ok": True, "answer": 42},
    )
    assert operations.get_by_tool_call("fast-call").terminal
    accepted = await operations.start(operation)
    assert accepted.status == "completed"
    assert accepted.output == {"ok": True, "answer": 42}
    assert publisher.operations[0].output == {"ok": True, "answer": 42}


async def test_operation_result_cannot_be_rebound_to_another_session() -> None:
    from dataclasses import replace

    from runtime_app.operations import OperationStoreGateway

    original_session = uuid4()
    store = InMemoryOperationStore()
    completed = Operation(
        operation_id="operation-scoped",
        session_id=original_session,
        tool_call_id="call-scoped",
        tool_name="create_teammate",
        correlation_id="call-scoped",
        idempotency_key=f"{original_session}:call-scoped",
        status="completed",
        output={"ok": True, "teammate": {"id": "original-only"}},
    )
    await store.start(completed)
    gateway = OperationStoreGateway(store)

    rebound = replace(
        completed,
        operation_id="other-operation",
        session_id=uuid4(),
        status="pending",
        output=None,
    )
    accepted = await gateway.start(rebound)

    assert accepted.operation_id == "other-operation"
    assert accepted.session_id == rebound.session_id
    assert accepted.status == "pending"
    assert accepted.output is None
    assert (await gateway.get_async("operation-scoped")).session_id == original_session


async def test_post_success_persistence_failure_recovers_original_mcp_result() -> None:
    store = InMemoryOperationStore()
    calls = 0

    class PersistingTool:
        async def invoke(self, args, context):
            nonlocal calls
            calls += 1
            self.payloads = getattr(self, "payloads", [])
            self.payloads.append(args)
            return {"ok": True, "operation_id": "external-42", "value": args["query"]}

    tool = PersistingTool()
    model = ScriptedToolModel(
        turns=[
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "search_compounds", "args": {"query": "target"}, "id": "call-persist"}
                ],
            ),
            AIMessage(content="完成"),
        ]
    )
    request = RuntimeRunRequest(
        session_id=uuid4(),
        tenant_id=uuid4(),
        user_id=uuid4(),
        session_kind="research_task",
        message=RuntimeMessage(id=uuid4(), seq=1, content=[{"type": "text", "text": "执行"}]),
        request_id="request-persist",
        active_skills=["molecule_screening"],
    )

    class FailingArchive:
        def __init__(self):
            self.tool_result_seen = False
            self.tool_call_seen = False

        async def append(self, draft, *args, **kwargs):
            from runtime_app.archive.model import ArchiveAppendResult, ArchiveUnavailable

            if draft.kind == "tool.call":
                self.tool_call_seen = True
            if draft.kind == "tool.result" and self.tool_call_seen:
                self.tool_result_seen = True
                raise ArchiveUnavailable("injected response persistence failure")
            return ArchiveAppendResult(record_id=draft.id, sequence=1, sha256=draft.sha256)

    writer = RecordingEvents()
    graph = ReActGraph(
        model,
        tools={"search_compounds": tool},
        checkpointer=InMemorySaver(),
        events=writer,
        operations=store,
        archive=FailingArchive(),
    ).compile()
    await RunOrchestrator(graph, writer, operations=store).run(request, "run-persist")

    assert calls == 1
    saved = store.get_by_tool_call("call-persist")
    assert saved is not None and saved.status == "completed"
    assert saved.output["operation_id"] == "external-42"

    recovered_model = ScriptedToolModel(
        turns=[
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "search_compounds", "args": {"query": "target"}, "id": "call-persist"}
                ],
            ),
            AIMessage(content="完成"),
        ]
    )
    recovered_graph = ReActGraph(
        recovered_model,
        tools={"search_compounds": tool},
        checkpointer=InMemorySaver(),
        events=writer,
        operations=store,
    ).compile()
    await RunOrchestrator(recovered_graph, writer, operations=store).run(
        request, "run-persist-retry"
    )

    assert calls == 1
    completed = [data for kind, data in writer.events if kind == SSEEventType.TOOL_CALL_COMPLETED]
    assert completed[-1]["output"]["value"] == "target"


async def test_uncertain_tool_start_is_not_blindly_replayed() -> None:
    session_id = uuid4()
    input_id = uuid4()
    store = InMemoryOperationStore()
    await store.start(
        Operation(
            operation_id="tool:unknown-call",
            session_id=session_id,
            tool_call_id="unknown-call",
            tool_name="search_compounds",
            correlation_id="unknown-call",
            idempotency_key="unknown-call",
            status="indeterminate",
            error={"code": "OUTCOME_UNKNOWN", "message": "是否开始未知", "retryable": False},
            work_id=str(input_id),
        )
    )
    calls = 0

    def dangerous(args):
        nonlocal calls
        calls += 1
        return {"ok": True}

    model = ScriptedToolModel(
        turns=[
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "search_compounds", "args": {"query": "target"}, "id": "unknown-call"}
                ],
            ),
            AIMessage(content="请先查询原操作结果"),
        ]
    )
    request = RuntimeRunRequest(
        session_id=session_id,
        tenant_id=uuid4(),
        user_id=uuid4(),
        session_kind="research_task",
        message=RuntimeMessage(id=input_id, seq=1, content=[{"type": "text", "text": "恢复"}]),
        request_id="request-unknown",
        active_skills=["molecule_screening"],
    )
    writer = RecordingEvents()
    graph = ReActGraph(
        model,
        tools={"search_compounds": dangerous},
        checkpointer=InMemorySaver(),
        events=writer,
        operations=store,
    ).compile()
    await RunOrchestrator(graph, writer, operations=store).run(request, "run-unknown")
    assert calls == 0
    completed = next(
        data for kind, data in writer.events if kind == SSEEventType.TOOL_CALL_COMPLETED
    )
    assert completed["status"] == "error"
    assert completed["error"]["code"] == "OUTCOME_UNKNOWN"


async def test_resume_receipt_survives_orchestrator_restart() -> None:
    from runtime_app.gate.idempotency import ResumeReceipt
    from runtime_app.gate.postgres_idempotency import OperationResumeReceiptStore

    operations = InMemoryOperationStore()
    store = OperationResumeReceiptStore(operations)
    session_id = str(uuid4())
    receipt = ResumeReceipt(run_id="resume-original", interrupt_id="gate-original")
    assert await store.put_if_absent(session_id, "same-key", receipt) == receipt

    restarted = OperationResumeReceiptStore(operations)
    assert await restarted.get(session_id, "same-key") == receipt
    assert await restarted.get_by_interrupt(session_id, "gate-original") == receipt
    assert (
        await restarted.put_if_absent(
            session_id, "another-key", ResumeReceipt(run_id="other", interrupt_id="gate-original")
        )
        == receipt
    )


async def test_memory_resume_receipts_do_not_reject_different_actors() -> None:
    from runtime_app.gate.idempotency import InMemoryIdempotencyStore, ResumeReceipt

    store = InMemoryIdempotencyStore()
    session_id = str(uuid4())
    receipt = ResumeReceipt(run_id="resume-worker-a", interrupt_id="gate-a", actor_id="teammate:a")
    await store.put_if_absent(session_id, "key-a", receipt)
    other = ResumeReceipt(run_id="resume-worker-b", interrupt_id="gate-a", actor_id="teammate:b")
    assert await store.put_if_absent(session_id, "key-b", other) == other
    assert await store.get_by_interrupt(session_id, "gate-a", actor_id="teammate:b") == other


@pytest.mark.django_db(databases=["default"], transaction=True)
@pytest.mark.asyncio
async def test_postgres_resume_receipt_survives_replacement_and_is_actor_scoped() -> None:
    from django.db import connections
    from psycopg.conninfo import make_conninfo
    from psycopg.rows import dict_row
    from psycopg_pool import AsyncConnectionPool
    from runtime_app.gate.idempotency import ResumeReceipt
    from runtime_app.gate.postgres_idempotency import OperationResumeReceiptStore
    from runtime_app.postgres_operations import PostgresOperationStore

    database = connections["default"].settings_dict
    schema = f"runtime_operation_{uuid4().hex}"
    conninfo = make_conninfo(
        host=database["HOST"],
        port=database["PORT"],
        dbname=database["NAME"],
        user=database["USER"],
        password=database["PASSWORD"],
    )
    dsn = make_conninfo(conninfo, options=f"-c search_path={schema}")
    import psycopg

    async with await psycopg.AsyncConnection.connect(conninfo, autocommit=True) as connection:
        await connection.execute(f'CREATE SCHEMA "{schema}"')
    pool = AsyncConnectionPool(
        conninfo=dsn,
        open=False,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
    )
    await pool.open()
    try:
        operations = PostgresOperationStore(pool)
        await operations.setup()
        store = OperationResumeReceiptStore(operations)
        session_id = str(uuid4())
        interrupt_id = f"postgres-gate-{uuid4()}"
        receipt = ResumeReceipt(
            run_id="postgres-resume", interrupt_id=interrupt_id, actor_id="teammate:a"
        )
        initial_key = f"key-{uuid4()}"
        assert await store.put_if_absent(session_id, initial_key, receipt) == receipt
        restarted = OperationResumeReceiptStore(PostgresOperationStore(pool))
        assert await restarted.get_by_interrupt(session_id, interrupt_id, "teammate:a") == receipt
        assert await restarted.get_by_interrupt(session_id, interrupt_id, "teammate:b") is None
        key = f"key-{uuid4()}"
        concurrent_interrupt = f"postgres-gate-{uuid4()}"
        concurrent_receipt = replace(receipt, interrupt_id=concurrent_interrupt)
        concurrent = await asyncio.gather(
            store.put_if_absent(session_id, key, concurrent_receipt),
            restarted.put_if_absent(
                session_id, key, replace(concurrent_receipt, run_id="different-runtime-run")
            ),
        )
        assert concurrent[0] == concurrent[1]
        winning_receipt = concurrent[0]
        assert winning_receipt.run_id in {"postgres-resume", "different-runtime-run"}
        assert winning_receipt.interrupt_id == concurrent_interrupt
        actor_b_receipt = ResumeReceipt(
            run_id="resume-b", interrupt_id="gate-b", actor_id="teammate:b"
        )
        assert await store.put_if_absent(session_id, key, actor_b_receipt) == actor_b_receipt
        assert await store.get(session_id, key, "teammate:a") == winning_receipt
        assert await store.get(session_id, key, "teammate:b") == actor_b_receipt
        async with pool.connection() as connection:
            cursor = await connection.execute(
                "SELECT COUNT(*) FROM mcp_operation WHERE tool_name = 'human_confirmation'"
            )
            assert await cursor.fetchone() == {"count": 3}
        actor_a = Operation(
            operation_id="actor-a-operation",
            session_id=UUID(session_id),
            tool_call_id="shared-call",
            tool_name="search_compounds",
            correlation_id="shared-call",
            idempotency_key="shared-idempotency",
            status="completed",
            output={"ok": True, "actor_id": "teammate:a"},
            actor_kind="teammate",
            actor_id="teammate:a",
        )
        actor_b = replace(
            actor_a,
            operation_id="actor-b-operation",
            actor_id="teammate:b",
            output={"ok": True, "actor_id": "teammate:b"},
        )
        assert (await operations.start(actor_a)).actor_id == "teammate:a"
        assert (await operations.start(actor_b)).actor_id == "teammate:b"
        recovered_a = await operations.get_by_tool_call_async(
            "shared-call", session_id=session_id, actor_id="teammate:a"
        )
        recovered_b = await operations.get_by_tool_call_async(
            "shared-call", session_id=session_id, actor_id="teammate:b"
        )
        assert recovered_a.operation_id == "actor-a-operation"
        assert recovered_b.operation_id == "actor-b-operation"
        next_task = replace(
            actor_a,
            operation_id="actor-a-next-task-operation",
            work_id="next-team-task",
            output={"ok": True, "actor_id": "teammate:a", "task": "next"},
        )
        assert (await operations.start(next_task)).operation_id == next_task.operation_id
        assert (
            await operations.get_by_tool_call_async(
                "shared-call", session_id=session_id, actor_id="teammate:a"
            )
        ).operation_id == "actor-a-operation"
        assert (
            await operations.get_by_tool_call_async(
                "shared-call",
                session_id=session_id,
                actor_id="teammate:a",
                work_id="next-team-task",
            )
        ).operation_id == next_task.operation_id
        restarted_operations = PostgresOperationStore(pool)
        assert (await restarted_operations.start(next_task)).operation_id == next_task.operation_id
    finally:
        await pool.close()
        async with await psycopg.AsyncConnection.connect(conninfo, autocommit=True) as connection:
            await connection.execute(f'DROP SCHEMA "{schema}" CASCADE')


async def test_identical_tool_call_ids_are_recovered_per_teammate() -> None:
    store = InMemoryOperationStore()
    calls = []
    worker_a = f"teammate:{uuid4()}"
    worker_b = f"teammate:{uuid4()}"

    class RecordingTool:
        async def invoke(self, args, context):
            calls.append((context.actor_id, args["query"]))
            return {"ok": True, "actor_id": context.actor_id, "query": args["query"]}

    model = ScriptedToolModel(
        turns=[
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "search_compounds", "args": {"query": "original"}, "id": "shared-call"}
                ],
            ),
            AIMessage(content="完成"),
        ]
    )
    request = RuntimeRunRequest(
        session_id=uuid4(),
        tenant_id=uuid4(),
        user_id=uuid4(),
        session_kind="research_task",
        message=RuntimeMessage(id=uuid4(), seq=1, content=[{"type": "text", "text": "查询"}]),
        request_id="request-worker-a",
        actor_kind="teammate",
        actor_id=worker_a,
        execution_id=worker_a,
        allowed_tools=["search_compounds"],
    )
    writer = RecordingEvents()
    graph = ReActGraph(
        model,
        tools={"search_compounds": RecordingTool()},
        checkpointer=InMemorySaver(),
        events=writer,
        operations=store,
    ).compile()
    orchestrator = RunOrchestrator(graph, writer, operations=store)
    await orchestrator.run(request, "run-worker-a")

    other = request.model_copy(
        update={
            "actor_id": worker_b,
            "execution_id": worker_b,
            "request_id": "request-worker-b",
            "message": RuntimeMessage(
                id=uuid4(), seq=1, content=[{"type": "text", "text": "另一协作者查询"}]
            ),
        }
    )
    await orchestrator.run(other, "run-worker-b")
    recovered_graph = ReActGraph(
        model,
        tools={"search_compounds": RecordingTool()},
        checkpointer=InMemorySaver(),
        events=writer,
        operations=store,
    ).compile()
    await RunOrchestrator(recovered_graph, writer, operations=store).run(
        request, "run-worker-a-retry"
    )

    assert calls == [(worker_a, "original"), (worker_b, "original")]
    completed = [data for kind, data in writer.events if kind == SSEEventType.TOOL_CALL_COMPLETED]
    assert [data["output"]["actor_id"] for data in completed] == [
        worker_a,
        worker_b,
        worker_a,
    ]
    saved_a = store.get_by_tool_call(
        "shared-call", session_id=str(request.session_id), actor_id=worker_a
    )
    saved_b = store.get_by_tool_call(
        "shared-call", session_id=str(request.session_id), actor_id=worker_b
    )
    assert saved_a.operation_id != saved_b.operation_id
    assert saved_a.idempotency_key != saved_b.idempotency_key


async def test_shared_resume_key_isolated_by_actor_in_persistent_store() -> None:
    import asyncio

    from runtime_app.gate.idempotency import ResumeReceipt
    from runtime_app.gate.postgres_idempotency import OperationResumeReceiptStore

    operations = InMemoryOperationStore()
    first_store = OperationResumeReceiptStore(operations)
    second_store = OperationResumeReceiptStore(operations)
    session_id = str(uuid4())
    first = ResumeReceipt(run_id="resume-a", interrupt_id="gate-a", actor_id="teammate:a")
    second = ResumeReceipt(run_id="resume-b", interrupt_id="gate-b", actor_id="teammate:b")

    saved = await asyncio.gather(
        first_store.put_if_absent(session_id, "shared-key", first),
        second_store.put_if_absent(session_id, "shared-key", second),
    )

    assert set(saved) == {first, second}
    assert await first_store.get(session_id, "shared-key", "teammate:a") == first
    assert await second_store.get(session_id, "shared-key", "teammate:b") == second


async def test_same_teammate_call_id_in_a_new_team_task_is_a_new_operation() -> None:
    """Durable retries share a task boundary; a new board task must execute anew."""
    session_id = uuid4()
    operations = InMemoryOperationStore()

    class RecordingTool:
        def __init__(self):
            self.calls = []

        async def invoke(self, args, context):
            self.calls.append(args["task"])
            return {"ok": True, "task": args["task"]}

    class NewTaskModel(ScriptedToolModel):
        def _turn_for(self, messages):
            if messages[-1].type == "tool":
                return AIMessage(content="本任务已完成")
            task = messages[-1].content
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "update_team_task",
                        "args": {"task": task},
                        "id": "shared-call",
                    }
                ],
            )

    tool = RecordingTool()
    events = RecordingEvents()
    graph = ReActGraph(
        NewTaskModel(),
        tools={"update_team_task": tool},
        checkpointer=InMemorySaver(),
        operations=operations,
        events=events,
        catalog=ToolCatalog(
            [ToolDefinition("update_team_task", "collaboration", {"type": "object"})]
        ),
    ).compile()
    orchestrator = RunOrchestrator(graph, events, operations=operations)
    for task_name in ("one", "two"):
        task_id = uuid4()
        request = RuntimeRunRequest(
            session_id=session_id,
            tenant_id=uuid4(),
            user_id=uuid4(),
            session_kind="research_task",
            message=RuntimeMessage(
                id=task_id, seq=1, content=[{"type": "text", "text": task_name}]
            ),
            request_id=f"request-{task_name}",
            actor_kind="teammate",
            actor_id="teammate:11111111-1111-4111-8111-111111111111",
            execution_id="teammate:11111111-1111-4111-8111-111111111111",
            team_task_id=task_id,
            allowed_tools=["update_team_task"],
            active_skills=["molecule_screening"],
        )
        await orchestrator.run(request, f"run-{task_name}")

    assert tool.calls == ["one", "two"]


async def test_new_main_message_does_not_recover_an_earlier_turns_tool_result() -> None:
    """A new user turn may reuse a provider call id without reusing its old result."""
    operations = InMemoryOperationStore()
    calls = []

    class RecordingTool:
        async def invoke(self, args, context):
            calls.append(args["query"])
            return {"ok": True, "query": args["query"]}

    class TurnModel(ScriptedToolModel):
        def _turn_for(self, messages):
            if messages[-1].type == "tool":
                return AIMessage(content="本轮完成")
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "search_compounds",
                        "args": {"query": messages[-1].content},
                        "id": "provider-call-1",
                    }
                ],
            )

    events = RecordingEvents()
    graph = ReActGraph(
        TurnModel(),
        tools={"search_compounds": RecordingTool()},
        checkpointer=InMemorySaver(),
        operations=operations,
        events=events,
    ).compile()
    orchestrator = RunOrchestrator(graph, events, operations=operations)
    session_id = uuid4()
    for query in ("first", "second"):
        request = RuntimeRunRequest(
            session_id=session_id,
            tenant_id=uuid4(),
            user_id=uuid4(),
            session_kind="research_task",
            message=RuntimeMessage(id=uuid4(), seq=1, content=[{"type": "text", "text": query}]),
            request_id=f"request-{query}",
            active_skills=["molecule_screening"],
        )
        await orchestrator.run(request, f"run-{query}")

    assert calls == ["first", "second"]


async def test_checkpoint_resume_adopts_accepted_operation_without_reinvocation() -> None:
    from runtime_app.archive import InMemoryArchiveRecorder
    from runtime_app.archive.model import ArchiveUnavailable

    session_id = uuid4()
    input_id = uuid4()
    store = InMemoryOperationStore()
    checkpointer = InMemorySaver()
    events = RecordingEvents()
    calls = 0

    class InterruptingArchive(InMemoryArchiveRecorder):
        def __init__(self):
            super().__init__()
            self.failed = False

        async def append(self, draft):
            if (
                not self.failed
                and draft.kind == "tool.result"
                and draft.payload.get("output", {}).get("pending")
            ):
                self.failed = True
                raise ArchiveUnavailable("interrupt after MCP acceptance")
            return await super().append(draft)

    archive = InterruptingArchive()

    class InterruptingTool:
        async def invoke(self, args, context):
            nonlocal calls
            calls += 1
            return {
                "ok": True,
                "pending": True,
                "operation_id": "external-after-interrupt",
                "correlation_id": "call-interrupted",
                "idempotency_key": "call-interrupted",
            }

    model = ScriptedToolModel(
        turns=[
            AIMessage(
                content="",
                tool_calls=[{"name": "compute_properties", "args": {}, "id": "call-interrupted"}],
            ),
            AIMessage(content="恢复完成"),
        ]
    )
    catalog = ToolCatalog([ToolDefinition("compute_properties", "properties", {"type": "object"})])
    graph = ReActGraph(
        model,
        tools={"compute_properties": InterruptingTool()},
        checkpointer=checkpointer,
        events=events,
        operations=store,
        archive=archive,
        catalog=catalog,
    ).compile()
    request = RuntimeRunRequest(
        session_id=session_id,
        tenant_id=uuid4(),
        user_id=uuid4(),
        session_kind="research_task",
        message=RuntimeMessage(id=input_id, seq=1, content=[{"type": "text", "text": "执行"}]),
        request_id="request-interrupted",
        active_skills=["molecule_screening"],
    )
    await RunOrchestrator(graph, events, operations=store, archive=archive).run(
        request, "run-interrupted"
    )
    accepted = Operation(
        operation_id="external-after-interrupt",
        session_id=session_id,
        tool_call_id="call-interrupted",
        tool_name="compute_properties",
        correlation_id="call-interrupted",
        idempotency_key="call-interrupted",
        status="pending",
        run_id="run-interrupted",
        work_id=str(input_id),
    )
    adopted = await store.adopt_pending(
        accepted, previous_id=f"tool:{session_id}:main:{input_id}:call-interrupted"
    )
    assert adopted == accepted

    class UnexpectedTool:
        async def invoke(self, args, context):
            raise AssertionError("accepted operation must not be invoked again")

    resumed_graph = ReActGraph(
        model,
        tools={"compute_properties": UnexpectedTool()},
        checkpointer=checkpointer,
        events=events,
        operations=store,
        archive=archive,
        catalog=catalog,
    ).compile()
    await RunOrchestrator(resumed_graph, events, operations=store, archive=archive).run(
        request, "run-recovered"
    )
    assert calls == 1
    assert store.get_by_tool_call("call-interrupted").operation_id == ("external-after-interrupt")
    statuses = [
        data["status"] for kind, data in events.events if kind == SSEEventType.SESSION_STATUS
    ]
    assert statuses[-1] == "waiting"


@pytest.mark.asyncio
async def test_deterministic_delivery_operation_uses_configured_tool_name() -> None:
    import asyncio
    from types import SimpleNamespace

    from runtime_app.operation_events import DeterministicOperation

    class Publisher:
        def __init__(self) -> None:
            self.calls: list[tuple[Operation, dict]] = []

        async def publish(self, operation: Operation, **details) -> None:
            self.calls.append((operation, details))

    publisher = Publisher()
    operation = DeterministicOperation(publisher, delay_seconds=0, tool_name="get_compound")
    context = SimpleNamespace(
        session_id=str(uuid4()),
        tool_call_id="call-delivery-async",
        tenant_id=str(uuid4()),
        user_id=str(uuid4()),
        request_id="run-1",
    )
    accepted = await operation.invoke({"compound_id": "issue-124-async-lease"}, context)
    assert accepted["pending"] is True
    assert accepted["operation_id"] == "demo-call-delivery-async"
    await asyncio.gather(*list(operation._tasks))
    saved, details = publisher.calls[0]
    assert saved.tool_name == "get_compound"
    assert details["status"] == "completed"
    assert details["output"] == {
        "ok": True,
        "answer": 42,
        "compound_id": "issue-124-async-lease",
    }
    await operation.aclose()


async def test_pending_internal_operation_becomes_indeterminate_without_replay() -> None:
    session_id = uuid4()
    input_id = uuid4()
    store = InMemoryOperationStore()
    internal_id = f"tool:{session_id}:main:{input_id}:call-pending"
    await store.start(
        Operation(
            operation_id=internal_id,
            session_id=session_id,
            tool_call_id="call-pending",
            tool_name="search_compounds",
            correlation_id="call-pending",
            idempotency_key=f"{session_id}:main:{input_id}:call-pending",
            status="pending",
            work_id=str(input_id),
        )
    )
    calls = 0

    def dangerous(args):
        nonlocal calls
        calls += 1
        return {"ok": True}

    model = ScriptedToolModel(
        turns=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "search_compounds",
                        "args": {"query": "target"},
                        "id": "call-pending",
                    }
                ],
            ),
            AIMessage(content="先说明未确定结果"),
        ]
    )
    request = RuntimeRunRequest(
        session_id=session_id,
        tenant_id=uuid4(),
        user_id=uuid4(),
        session_kind="research_task",
        message=RuntimeMessage(id=input_id, seq=1, content=[{"type": "text", "text": "恢复"}]),
        request_id="request-pending-internal",
        active_skills=["molecule_screening"],
    )
    writer = RecordingEvents()
    graph = ReActGraph(
        model,
        tools={"search_compounds": dangerous},
        checkpointer=InMemorySaver(),
        events=writer,
        operations=store,
    ).compile()
    await RunOrchestrator(graph, writer, operations=store).run(
        request, "run-pending-internal"
    )

    assert calls == 0
    completed = next(
        data for kind, data in writer.events if kind == SSEEventType.TOOL_CALL_COMPLETED
    )
    assert completed["status"] == "error"
    assert completed["error"]["code"] == "OUTCOME_UNKNOWN"
    saved = store.get_by_tool_call("call-pending")
    assert saved is not None
    assert saved.status == "indeterminate"
    assert saved.error["code"] == "OUTCOME_UNKNOWN"


async def test_pending_accepted_operation_remains_a_wait_without_replay() -> None:
    session_id = uuid4()
    input_id = uuid4()
    store = InMemoryOperationStore()
    await store.start(
        Operation(
            operation_id="accepted-operation",
            session_id=session_id,
            tool_call_id="call-accepted",
            tool_name="compute_properties",
            correlation_id="call-accepted",
            idempotency_key="call-accepted",
            status="pending",
            work_id=str(input_id),
        )
    )
    calls = 0

    class UnexpectedTool:
        async def invoke(self, args, context):
            nonlocal calls
            calls += 1
            return {"ok": True}

    model = ScriptedToolModel(
        turns=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "compute_properties",
                        "args": {},
                        "id": "call-accepted",
                    }
                ],
            ),
            AIMessage(content="等待完成"),
        ]
    )
    request = RuntimeRunRequest(
        session_id=session_id,
        tenant_id=uuid4(),
        user_id=uuid4(),
        session_kind="research_task",
        message=RuntimeMessage(id=input_id, seq=1, content=[{"type": "text", "text": "等待"}]),
        request_id="request-accepted-pending",
        active_skills=["molecule_screening"],
    )
    writer = RecordingEvents()
    graph = ReActGraph(
        model,
        tools={"compute_properties": UnexpectedTool()},
        checkpointer=InMemorySaver(),
        events=writer,
        operations=store,
        catalog=ToolCatalog(
            [ToolDefinition("compute_properties", "properties", {"type": "object"})]
        ),
    ).compile()
    await RunOrchestrator(graph, writer, operations=store).run(
        request, "run-accepted-pending"
    )

    assert calls == 0
    assert [data["status"] for kind, data in writer.events if kind == SSEEventType.SESSION_STATUS][
        -1
    ] == "waiting"
    saved = store.get_by_tool_call("call-accepted")
    assert saved is not None and saved.status == "pending"


async def test_indeterminate_wait_recovery_publishes_explainable_failure() -> None:

    session_id = uuid4()
    operation = Operation(
        operation_id="indeterminate-wait",
        session_id=session_id,
        tool_call_id="call-indeterminate-wait",
        tool_name="search_compounds",
        correlation_id="call-indeterminate-wait",
        idempotency_key="call-indeterminate-wait",
        status="indeterminate",
        output=None,
        error=None,
        run_id="run-indeterminate",
    )
    store = InMemoryOperationStore()
    await store.start(operation)

    class Publisher:
        def __init__(self) -> None:
            self.calls = []

        async def publish(self, saved, **details):
            self.calls.append((saved, details))

    class Orchestrator:
        async def checkpoint_for(self, requested_session, execution_id=None):
            assert requested_session == session_id
            return type(
                "Snapshot",
                (),
                {
                    "values": {
                        "pending_waits": [{"operation_id": operation.operation_id}],
                        "tenant_id": str(uuid4()),
                        "user_id": str(uuid4()),
                    }
                },
            )()

    publisher = Publisher()
    delivery = DurableOperationDelivery(store, publisher)
    assert await delivery.recover(Orchestrator()) == 1
    assert len(publisher.calls) == 1
    saved, details = publisher.calls[0]
    assert saved.status == "failed"
    assert saved.error["code"] == "OUTCOME_UNKNOWN"
    assert (details.get("error") or saved.error)["code"] == "OUTCOME_UNKNOWN"
    assert await delivery.recover(Orchestrator()) == 0
