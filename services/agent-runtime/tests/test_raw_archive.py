from __future__ import annotations

import hashlib
import json
import os
from typing import Any
from uuid import UUID, uuid4

from adapter.db.archive.repository import DjangoRawArchiveRepository
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import ConfigDict
from runtime_app.archive.adapter import DjangoArchiveRecorder
from runtime_app.context import ContextBudget
from runtime_app.graph import ReActGraph
from runtime_app.llm import ScriptedToolModel
from runtime_app.runner import RunOrchestrator
from sextans_contracts import RuntimeMessage, RuntimeRunRequest, SSEEventType


class FakeEventWriter:
    def __init__(self) -> None:
        self.events: list[tuple[str, SSEEventType, dict[str, Any]]] = []

    async def emit(self, session_id, event_type, data) -> str:
        self.events.append((str(session_id), event_type, data))
        return str(len(self.events))


def make_request() -> RuntimeRunRequest:
    return RuntimeRunRequest(
        session_id=uuid4(),
        tenant_id=uuid4(),
        user_id=uuid4(),
        session_kind="research_task",
        message=RuntimeMessage(
            id=uuid4(), seq=1, content=[{"type": "text", "text": "读取完整实验数据"}]
        ),
        request_id="req-archive-tool",
        active_skills=["molecule_screening"],
    )


async def test_tool_result_is_archived_before_the_prompt_preview_truncates_it() -> None:

    raw_payload = {"ok": True, "report": "原始结果-" + ("完整数据" * 4000)}
    model = ScriptedToolModel(
        turns=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "search_compounds",
                        "args": {"query": "全部记录"},
                        "id": "call-large",
                    }
                ],
            ),
            AIMessage(content="已读取"),
        ]
    )
    repository = DjangoRawArchiveRepository()
    archive = DjangoArchiveRecorder(repository)
    writer = FakeEventWriter()
    graph = ReActGraph(
        model,
        tools={"search_compounds": lambda args: raw_payload},
        checkpointer=InMemorySaver(),
        events=writer,
        archive=archive,
        context_budget=ContextBudget(max_tokens=80000, tool_output_max_chars=12000),
    ).compile()
    request = make_request()

    await RunOrchestrator(graph, writer, archive=archive).run(request, "run-archive-large")

    import asyncio

    records = await asyncio.to_thread(
        repository.list_for_session, request.tenant_id, request.session_id
    )
    result = next(record for record in records if record.kind == "tool.result")
    assert result.payload["output"] == raw_payload
    assert json.loads(result.payload_text)["output"] == raw_payload
    assert result.sha256 == hashlib.sha256(result.payload_text.encode("utf-8")).hexdigest()
    assert result.integrity == "complete"

    snapshot = await graph.aget_state({"configurable": {"thread_id": str(request.session_id)}})
    prompt_result = next(
        message for message in snapshot.values["messages"] if isinstance(message, ToolMessage)
    )
    assert len(prompt_result.content) <= 12000
    assert len(result.payload_text) > 12000


async def test_archive_outage_after_a_model_tool_call_prevents_side_effects() -> None:
    from runtime_app.archive import InMemoryArchiveRecorder

    class Outage(InMemoryArchiveRecorder):
        def __init__(self) -> None:
            super().__init__()
            self.fail = False

        async def append(self, draft):
            if draft.kind == "model.response":
                self.fail = True
            if self.fail:
                raise ConnectionError("archive database unavailable")
            return await super().append(draft)

    invoked: list[dict[str, Any]] = []
    archive = Outage()
    writer = FakeEventWriter()
    model = ScriptedToolModel(
        turns=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "search_compounds",
                        "args": {"query": "不得执行"},
                        "id": "call-blocked",
                    }
                ],
            ),
            AIMessage(content="不应完成"),
        ]
    )
    graph = ReActGraph(
        model,
        tools={"search_compounds": lambda args: invoked.append(args)},
        checkpointer=InMemorySaver(),
        events=writer,
        archive=archive,
    ).compile()
    request = make_request()
    await RunOrchestrator(graph, writer, archive=archive).run(request, "run-archive-outage")

    archive.fail = True
    assert invoked == []
    error = next(event for event in writer.events if event[1] == SSEEventType.ERROR)
    assert error[2]["code"] == "UPSTREAM_UNAVAILABLE"
    assert "档案" in error[2]["message"]
    assert not [
        event
        for event in writer.events
        if event[1] == SSEEventType.MESSAGE_COMPLETED and event[2]["status"] == "completed"
    ]
    assert any(event[2].get("status") == "archive_failed" for event in writer.events)


async def test_model_wire_fields_usage_and_trim_references_are_archived() -> None:
    from adapter.db.archive.repository import DjangoRawArchiveRepository
    from runtime_app.archive.adapter import DjangoArchiveRecorder

    class ObservedToolModel(ScriptedToolModel):
        model_config = ConfigDict(extra="allow")

        async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
            self.observed_interactions = [
                {"phase": "request", "raw": {"messages": ["system", "developer", "user"]}},
                {
                    "phase": "response",
                    "raw": {
                        "choices": [{"delta": {"reasoning_content": "provider 显式推理"}}],
                        "usage": {"prompt_tokens": 12, "completion_tokens": 2},
                    },
                },
            ]
            async for chunk in super()._astream(messages, stop, run_manager, **kwargs):
                yield chunk

    repository = DjangoRawArchiveRepository()
    archive = DjangoArchiveRecorder(repository)
    writer = FakeEventWriter()
    model = ObservedToolModel(
        turns=[
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "search_compounds", "args": {"query": "长结果"}, "id": "call-trim"}
                ],
            ),
            AIMessage(content="已整理"),
        ]
    )
    graph = ReActGraph(
        model,
        tools={"search_compounds": lambda args: {"ok": True, "result": "长" * 13000}},
        checkpointer=InMemorySaver(),
        events=writer,
        archive=archive,
        context_budget=ContextBudget(max_tokens=250, tool_output_max_chars=12000),
    ).compile()
    request = make_request()
    await RunOrchestrator(graph, writer, archive=archive).run(request, "run-wire-trim")

    import asyncio

    records = await asyncio.to_thread(
        repository.list_for_session, request.tenant_id, request.session_id
    )
    interactions = [record for record in records if record.kind == "model.interaction"]
    assert any(item.payload["raw"]["phase"] == "response" for item in interactions)
    assert any(
        item.payload["raw"]["raw"]["usage"] == {"prompt_tokens": 12, "completion_tokens": 2}
        for item in interactions
        if item.payload["raw"]["phase"] == "response"
    )
    trim = next(record for record in records if record.kind == "context.trimmed")
    assert trim.payload["prompt_trimmed"] is True
    assert trim.payload["raw_records_retained"] is True
    assert trim.references
    assert trim.payload["omitted_record_ids"] == [str(ref) for ref in trim.references]
    status = await asyncio.to_thread(repository.status, request.tenant_id, request.session_id)
    assert status.prompt_trimmed is True


async def test_dropped_ai_message_has_a_raw_record_reference_in_trim_decision() -> None:
    from langchain_core.messages import HumanMessage
    from runtime_app.archive import InMemoryArchiveRecorder
    from runtime_app.llm import ScriptedChatModel

    archive = InMemoryArchiveRecorder()
    model = ScriptedChatModel(responder=lambda messages: "只保留当前问题")
    graph = ReActGraph(
        model,
        checkpointer=InMemorySaver(),
        archive=archive,
        context_budget=ContextBudget(max_tokens=120, tool_output_max_chars=12000),
    ).compile()
    config = {"configurable": {"thread_id": str(uuid4())}}
    base = {
        "session_id": str(uuid4()),
        "tenant_id": str(uuid4()),
        "user_id": str(uuid4()),
        "session_kind": "research_task",
        "request_id": "req-trim-old",
        "run_id": "run-trim-old",
        "active_skills": [],
        "available_skills": [],
        "artifacts": [],
        "review_mode": "auto",
        "tool_call_times": [],
    }
    await graph.ainvoke({"messages": [HumanMessage(content="旧问题" * 200)], **base}, config=config)
    await graph.ainvoke({"messages": [HumanMessage(content="当前问题")], **base}, config=config)

    records = await archive.list_records(UUID(base["session_id"]))
    trims = [record for record in records if record.kind == "context.trimmed"]
    assert trims
    assert any(trim.references for trim in trims)


async def test_postgres_archive_is_idempotent_and_survives_event_expiry() -> None:
    from adapter.storage.archive import InMemoryRawObjectStore
    from psycopg_pool import AsyncConnectionPool
    from runtime_app.archive.model import ArchiveActor, ArchiveDraft
    from runtime_app.archive.postgres import PostgresArchiveRecorder

    class AsyncObjects:
        def __init__(self, inner):
            self.inner = inner

        async def put(self, key, data, content_type):
            self.inner.put(key, data, content_type)

        async def get(self, key):
            return self.inner.get(key)

        async def promote(self, staging_key, final_key):
            self.inner.promote(staging_key, final_key)

        async def list_keys(self, prefix):
            return self.inner.list_keys(prefix)

    from runtime_app.config import Settings

    database_url = Settings.from_env().database_url
    database_url = database_url.replace("/sextans", "/" + os.environ["POSTGRES_TEST_DB"])
    settings_for_archive = Settings(
        database_url=database_url,
        redis_url="redis://localhost",
        internal_jwt_secret="test",
        llm=Settings.from_env().llm,
    )
    pool = AsyncConnectionPool(settings_for_archive.conninfo("session"), open=False)
    await pool.open()
    objects = AsyncObjects(InMemoryRawObjectStore())
    recorder = PostgresArchiveRecorder(pool, objects)
    actor = ArchiveActor(str(uuid4()), str(uuid4()), str(uuid4()), "run-postgres-idempotent")
    draft = ArchiveDraft.create(
        actor=actor, kind="tool.result", payload={"result": "永久原始字节" * 5000}
    )
    try:
        first = await recorder.append(draft)
        second = await recorder.append(draft)
        assert first == second
        async with pool.connection() as connection:
            cursor = await connection.execute(
                "SELECT COUNT(*), MIN(sequence), MAX(sequence) "
                "FROM raw_archive_record WHERE session_id = %s",
                (actor.session_id,),
            )
            assert await cursor.fetchone() == (1, 1, 1)
        assert objects.inner.list_keys("raw/") == [
            f"raw/{actor.tenant_id}/{actor.session_id}/{draft.id}/{draft.sha256}.json"
        ]
        records = await recorder.list_records(UUID(actor.session_id))
        assert len(records) == 1
        assert records[0].id == draft.id
        assert records[0].kind == "tool.result"
        assert records[0].payload == draft.payload
        assert records[0].actor.user_id == actor.user_id
    finally:
        await pool.close()


async def test_tool_record_references_do_not_cross_task_boundaries() -> None:
    from langchain_core.messages import ToolMessage
    from runtime_app.archive import InMemoryArchiveRecorder
    from runtime_app.archive.capture import ArchiveCapture

    capture = ArchiveCapture(InMemoryArchiveRecorder())
    message = ToolMessage(content="完整结果", tool_call_id="provider-reused-call-id")
    first = {"session_id": str(uuid4())}
    second = {"session_id": str(uuid4())}
    record_id = uuid4()
    capture.bind_message(first, message, record_id)

    assert capture.reference_for_message(first, message) == record_id
    assert capture.reference_for_message(second, message) is None


async def test_tool_archive_retains_complete_validation_and_exploration_identity() -> None:
    from domain_validation_support import DomainValidationTestReport
    from langchain_core.messages import HumanMessage
    from langgraph.types import Command
    from runtime_app.archive import InMemoryArchiveRecorder

    archive = InMemoryArchiveRecorder()
    artifact_id = uuid4()
    report = DomainValidationTestReport.make(artifact_id)
    report.update(
        {
            "status": "indeterminate",
            "passed": False,
            "artifact_id": None,
            "artifact_payload_hash": None,
        }
    )
    payload = {
        "ok": True,
        "validation": report,
        "artifact_card": {
            "artifact_type": "formulation_candidates",
            "title": "探索记录",
            "payload": {},
            "validation": report,
            "validation_state": "indeterminate",
        },
    }
    model = ScriptedToolModel(
        turns=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "rank_candidates",
                        "args": {
                            "candidates": [{"molecule_id": "M-1"}],
                            "criteria": {"weights": {"logp": -1}},
                        },
                        "id": "call-indeterminate",
                    }
                ],
            ),
            AIMessage(content="无法判定"),
        ]
    )
    request = make_request().model_copy(update={"active_skills": ["molecule_screening"]})
    graph = ReActGraph(
        model,
        tools={"rank_candidates": lambda args: payload},
        checkpointer=InMemorySaver(),
        events=FakeEventWriter(),
        archive=archive,
    ).compile()

    interrupt = await graph.ainvoke(
        {
            "messages": [HumanMessage(content="核验并发布配方")],
            "session_id": str(request.session_id),
            "tenant_id": str(request.tenant_id),
            "user_id": str(request.user_id),
            "session_kind": request.session_kind,
            "request_id": request.request_id,
            "run_id": "run-archive-validation",
            "active_skills": request.active_skills,
            "available_skills": [],
            "artifacts": [],
            "review_mode": "manual",
            "tool_call_times": [],
        },
        {"configurable": {"thread_id": str(request.session_id)}},
    )
    assert interrupt
    await graph.ainvoke(
        Command(resume={"action": "confirm"}),
        {"configurable": {"thread_id": str(request.session_id)}},
    )

    records = await archive.list_records(request.session_id)
    result = next(
        record
        for record in records
        if record.kind == "tool.result" and "deterministic_evidence" in record.payload
    )
    assert result.payload["output"]["validation"] == report
    evidence = result.payload["deterministic_evidence"]
    assert evidence["complete_report"] == report
    assert evidence["rule_set_version"] == report["rule_set_version"]
    assert evidence["reproducibility"] == "verifiable"
    assert evidence["artifact_identity"] is None
    assert evidence["exploration_record_identity"] is None
