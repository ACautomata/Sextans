from __future__ import annotations

import asyncio
import hashlib
import json
import os
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

from adapter.db.archive.repository import DjangoRawArchiveRepository
from adapter.storage.archive import InMemoryRawObjectStore
from domain_validation_support import DomainValidationTestReport
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from psycopg_pool import AsyncConnectionPool
from pydantic import ConfigDict, Field, PrivateAttr
from runtime.app.archive import InMemoryArchiveRecorder
from runtime.app.archive.adapter import DjangoArchiveRecorder
from runtime.app.archive.capture import ArchiveCapture
from runtime.app.archive.model import ArchiveActor, ArchiveDraft
from runtime.app.archive.postgres import PostgresArchiveRecorder
from runtime.app.authoritative_records import PostgresSourceToolResultReader
from runtime.app.config import Settings
from runtime.app.context import ContextBudget
from runtime.app.graph import ReActGraph
from runtime.app.llm import ScriptedChatModel, ScriptedToolModel
from runtime.app.presentation.model import PresentationContext
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.catalog import ToolCatalog
from sextans.contracts import RuntimeMessage, RuntimeRunRequest, SSEEventType


class FakeEventWriter:
    def __init__(self) -> None:
        self.events: list[tuple[str, SSEEventType, dict[str, Any]]] = []

    async def emit(self, session_id, event_type, data) -> str:
        self.events.append((str(session_id), event_type, data))
        return str(len(self.events))


class Outage:
    """Archive recorder that fails once a model response is archived."""

    def __init__(self) -> None:
        self._delegate = InMemoryArchiveRecorder()
        self.fail = False

    async def append(self, draft):
        if draft.kind == "model.response":
            self.fail = True
        if self.fail:
            raise ConnectionError("archive database unavailable")
        return await self._delegate.append(draft)

    async def list_records(self, session_id):
        return await self._delegate.list_records(session_id)


class ObservedToolModel(BaseChatModel):
    """Scripted tool model that records raw provider observations while streaming."""

    model_config = ConfigDict(extra="allow")

    turns: list[AIMessage] = Field(default_factory=list)
    observed_interactions: list[Any] = Field(default_factory=list)
    _scripted: ScriptedToolModel = PrivateAttr()

    def model_post_init(self, __context: Any) -> None:
        self._scripted = ScriptedToolModel(turns=self.turns)

    @property
    def _llm_type(self) -> str:
        return "scripted-tool-fake"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        return self._scripted._generate(messages)

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs) -> AsyncIterator[Any]:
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
        async for chunk in self._scripted._astream(messages, stop, run_manager, **kwargs):
            yield chunk


class AsyncRawObjectStoreAdapter:
    """Async adapter around the synchronous in-memory raw object store."""

    def __init__(self, inner) -> None:
        self.inner = inner

    async def put(self, key, data, content_type):
        self.inner.put(key, data, content_type)

    async def get(self, key):
        return self.inner.get(key)

    async def promote(self, staging_key, final_key):
        self.inner.promote(staging_key, final_key)

    async def list_keys(self, prefix):
        return self.inner.list_keys(prefix)


class TestRawArchive:
    def make_request(self) -> RuntimeRunRequest:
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

    async def test_tool_result_is_archived_and_retained_before_prompt_preview_truncation(
        self,
    ) -> None:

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
        request = self.make_request()

        await RunOrchestrator(graph, writer, archive=archive).run(request, "run-archive-large")

        records = await asyncio.to_thread(
            repository.list_for_session, request.tenant_id, request.session_id
        )
        result = next(record for record in records if record.kind == "tool.result")
        assert result.payload["output"] == raw_payload
        assert json.loads(result.payload_text)["output"] == raw_payload
        assert result.sha256 == hashlib.sha256(result.payload_text.encode("utf-8")).hexdigest()
        assert result.integrity == "complete"

        snapshot = await graph.aget_state({"configurable": {"thread_id": str(request.session_id)}})
        stored_result = next(
            message for message in snapshot.values["messages"] if isinstance(message, ToolMessage)
        )
        assert json.loads(stored_result.content) == raw_payload
        assert len(stored_result.content) > 12000
        assert len(result.payload_text) > 12000

    async def test_conformer_payload_is_archived_in_full_before_prompt_truncation(self) -> None:
        atoms = [
            {
                "element": "C",
                "x": round(index * 1.2345, 4),
                "y": round(index * 0.4321, 4),
                "z": round(index * 0.1234, 4),
            }
            for index in range(400)
        ]
        conformer_payload = {
            "schema_version": "1",
            "ok": True,
            "results": [
                {
                    "smiles": "C" * 400,
                    "valid": True,
                    "molecular_formula": "C400",
                    "molecular_weight": 4804.4,
                    "properties": {"molecular_weight": 4804.4},
                    "conformer": {
                        "method": "rdkit-etkdg-v3-mmff94",
                        "seed": 98859589,
                        "units": "angstrom",
                        "atoms": atoms,
                        "bonds": [],
                    },
                    "conformer_error": None,
                    "error": None,
                    "error_code": None,
                }
            ],
            "valid_count": 1,
            "invalid_count": 0,
            "summary": "共计算 1 个分子，成功 1 个，无效 0 个",
        }
        model = ScriptedToolModel(
            turns=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "compute_properties",
                            "args": {
                                "smiles": ["C"],
                                "properties": ["molecular_weight"],
                                "include_conformer": True,
                            },
                            "id": "call-conformer",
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
            tools={"compute_properties": lambda args: conformer_payload},
            checkpointer=InMemorySaver(),
            events=writer,
            archive=archive,
            context_budget=ContextBudget(max_tokens=80000, tool_output_max_chars=12000),
        ).compile()
        request = self.make_request()

        await RunOrchestrator(graph, writer, archive=archive).run(request, "run-archive-conformer")

        records = await asyncio.to_thread(
            repository.list_for_session, request.tenant_id, request.session_id
        )
        result = next(record for record in records if record.kind == "tool.result")
        assert result.payload["output"] == conformer_payload
        archived_output = json.loads(result.payload_text)["output"]
        assert archived_output["results"][0]["conformer"]["atoms"] == atoms
        assert result.sha256 == hashlib.sha256(result.payload_text.encode("utf-8")).hexdigest()
        assert result.integrity == "complete"
        assert len(result.payload_text) > 12000

        snapshot = await graph.aget_state({"configurable": {"thread_id": str(request.session_id)}})
        stored_result = next(
            message for message in snapshot.values["messages"] if isinstance(message, ToolMessage)
        )
        stored_output = json.loads(stored_result.content)
        assert stored_output["results"][0]["conformer"]["atoms"] == atoms
        assert len(stored_result.content) > 12000

        other_tenant = await asyncio.to_thread(
            repository.list_for_session, uuid4(), request.session_id
        )
        assert other_tenant == []
        other_session = await asyncio.to_thread(
            repository.list_for_session, request.tenant_id, uuid4()
        )
        assert other_session == []

    async def test_archive_outage_after_a_model_tool_call_prevents_side_effects(self) -> None:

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
        request = self.make_request()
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

    async def test_model_wire_fields_usage_and_trim_references_are_archived(self) -> None:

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
        request = self.make_request()
        await RunOrchestrator(graph, writer, archive=archive).run(request, "run-wire-trim")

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

    async def test_dropped_ai_message_has_a_raw_record_reference_in_trim_decision(self) -> None:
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
        await graph.ainvoke(
            {"messages": [HumanMessage(content="旧问题" * 200)], **base}, config=config
        )
        await graph.ainvoke({"messages": [HumanMessage(content="当前问题")], **base}, config=config)

        records = await archive.list_records(UUID(base["session_id"]))
        trims = [record for record in records if record.kind == "context.trimmed"]
        assert trims
        assert any(trim.references for trim in trims)

    async def test_postgres_archive_is_idempotent_and_survives_event_expiry(self) -> None:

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
        objects = AsyncRawObjectStoreAdapter(InMemoryRawObjectStore())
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

    async def test_postgres_source_reader_reads_only_complete_tenant_scoped_mcp_results(
        self,
    ) -> None:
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
        objects = AsyncRawObjectStoreAdapter(InMemoryRawObjectStore())
        recorder = PostgresArchiveRecorder(pool, objects)
        reader = PostgresSourceToolResultReader(pool, objects, ToolCatalog.default())
        actor = ArchiveActor(str(uuid4()), str(uuid4()), str(uuid4()), "run-source-reader")
        other_actor = ArchiveActor(
            str(uuid4()), actor.user_id, actor.session_id, "run-source-reader-other"
        )
        output = {"ok": True, "items": [{"smiles": "C1COC(=O)O1"}], "total": 1}
        try:
            draft = ArchiveDraft.create(
                actor=actor,
                kind="tool.result",
                correlation_id="call-pg-q1",
                payload={
                    "tool_call_id": "call-pg-q1",
                    "tool_name": "search_compounds",
                    "status": "success",
                    "output": output,
                },
            )
            await recorder.append(draft)
            foreign = ArchiveDraft.create(
                actor=other_actor,
                kind="tool.result",
                correlation_id="call-pg-foreign",
                payload={
                    "tool_call_id": "call-pg-foreign",
                    "tool_name": "search_compounds",
                    "status": "success",
                    "output": {"ok": True, "foreign": True},
                },
            )
            await recorder.append(foreign)
            context = PresentationContext(
                tenant_id=actor.tenant_id,
                user_id=actor.user_id,
                session_id=actor.session_id,
            )
            found = await reader.read("call-pg-q1", context)
            assert found.found and found.usable
            assert found.output == output

            wrong_tenant = await reader.read(
                "call-pg-q1",
                PresentationContext(
                    tenant_id=str(uuid4()),
                    user_id=actor.user_id,
                    session_id=actor.session_id,
                ),
            )
            assert not wrong_tenant.found
            foreign_same_session = await reader.read("call-pg-foreign", context)
            assert not foreign_same_session.found
        finally:
            await pool.close()

    async def test_tool_record_references_do_not_cross_task_boundaries(self) -> None:
        capture = ArchiveCapture(InMemoryArchiveRecorder())
        message = ToolMessage(content="完整结果", tool_call_id="provider-reused-call-id")
        first = {"session_id": str(uuid4())}
        second = {"session_id": str(uuid4())}
        record_id = uuid4()
        capture.bind_message(first, message, record_id)

        assert capture.reference_for_message(first, message) == record_id
        assert capture.reference_for_message(second, message) is None

    async def test_tool_archive_retains_complete_validation_and_exploration_identity(self) -> None:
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
        request = self.make_request().model_copy(update={"active_skills": ["molecule_screening"]})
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
