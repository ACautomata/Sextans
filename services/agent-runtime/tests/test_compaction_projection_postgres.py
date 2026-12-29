from __future__ import annotations

import json
import os
import re
from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import pytest
from adapter.storage.archive import InMemoryRawObjectStore
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    BaseMessage,
)
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from pydantic import Field
from runtime.app.archive.model import ArchiveActor, ArchiveDraft
from runtime.app.archive.postgres import PostgresArchiveRecorder
from runtime.app.compaction.model import CompactionConfig
from runtime.app.config import Settings
from runtime.app.context import ContextBudget, ToolResultRetention
from runtime.app.events import NullEventWriter
from runtime.app.graph import ReActGraph
from runtime.app.projection_store import (
    PostgresArchiveContentReader,
    PostgresArchiveSequenceLookup,
    PostgresProjectionRepository,
)
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.catalog import ToolCatalog, ToolDefinition
from sextans.contracts import RuntimeMessage, RuntimeRunRequest


class PgMemoryObjectStore:
    def __init__(self) -> None:
        self.inner = InMemoryRawObjectStore()

    async def put(self, key: str, data: bytes, content_type: str) -> None:
        self.inner.put(key, data, content_type)

    async def get(self, key: str) -> bytes:
        return self.inner.get(key)

    async def promote(self, staging_key: str, final_key: str) -> None:
        self.inner.promote(staging_key, final_key)

    async def discard_staging(self, key: str) -> bool:
        self.inner.discard_staging(key)
        return True

    async def list_keys(self, prefix: str) -> list[str]:
        return self.inner.list_keys(prefix)


class PgProjectionFixtures:
    def make_dsn(self, schema: str) -> str:
        settings = Settings.from_env()
        base = settings.database_url.replace(
            "/sextans", "/" + os.environ["POSTGRES_TEST_DB"]
        )
        return settings.__class__(
            database_url=base,
            redis_url=settings.redis_url,
            internal_jwt_secret=settings.internal_jwt_secret,
            llm=settings.llm,
        ).conninfo(schema)


pg_fixtures = PgProjectionFixtures()


class TestPostgresArchiveContentReader:
    @pytest.fixture
    async def archive_pool(self) -> AsyncIterator[AsyncConnectionPool]:
        pool = AsyncConnectionPool(
            pg_fixtures.make_dsn("session"),
            open=False,
            kwargs={"autocommit": True, "prepare_threshold": 0},
        )
        await pool.open()
        try:
            yield pool
        finally:
            await pool.close()

    async def test_reads_only_scoped_full_content_without_snapshots(
        self, archive_pool: AsyncConnectionPool
    ) -> None:
        objects = PgMemoryObjectStore()
        recorder = PostgresArchiveRecorder(archive_pool, objects)
        session_id = uuid4()
        main_actor = ArchiveActor(
            str(uuid4()),
            str(uuid4()),
            str(session_id),
            "run-pg-cr",
            kind="main_assistant",
            id="main",
        )
        tm_actor = ArchiveActor(
            str(uuid4()),
            str(uuid4()),
            str(session_id),
            "run-pg-cr-tm",
            kind="teammate",
            id="teammate:pg",
        )
        user_res = await recorder.append(
            ArchiveDraft.create(
                actor=main_actor,
                kind="user.input",
                payload={"message": {"content": "固化压力不得超过 4 MPa。"}},
            )
        )
        full_output = "常规前缀" * 20000 + "实测读数：样品 X-9 的导热系数为 0.834 W/mK。"
        tool_res = await recorder.append(
            ArchiveDraft.create(
                actor=main_actor,
                kind="tool.result",
                correlation_id="call-pg-tool-1",
                payload={
                    "tool_call_id": "call-pg-tool-1",
                    "tool_name": "measure_tool",
                    "output": {"report": full_output},
                },
            )
        )
        snap_res = await recorder.append(
            ArchiveDraft.create(
                actor=main_actor,
                kind="model.request",
                payload={"messages": ["固化压力不得超过 4 MPa。"]},
            )
        )
        tm_res = await recorder.append(
            ArchiveDraft.create(
                actor=tm_actor,
                kind="user.input",
                payload={"message": {"content": "协作者约束：湿度不超过 30%。"}},
            )
        )

        reader = PostgresArchiveContentReader(archive_pool, objects)
        records = await reader.content_records(
            session_id,
            actor_kind="main_assistant",
            actor_id="main",
            record_ids=[user_res.record_id, snap_res.record_id, tm_res.record_id],
            tool_call_ids=["call-pg-tool-1"],
            to_seq=tool_res.sequence,
        )
        by_id = {record.id: record for record in records}
        assert set(by_id) == {user_res.record_id, tool_res.record_id}
        tool_record = by_id[tool_res.record_id]
        assert isinstance(tool_record.payload, dict)
        assert tool_record.payload["output"]["report"] == full_output


class PgLedgerScriptModel(BaseChatModel):
    seen: list[list[BaseMessage]] = Field(default_factory=list)
    last_context: str = ""

    @property
    def _llm_type(self) -> str:
        return "pg-ledger-script-model"

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self

    def _step(self, messages: list[BaseMessage]) -> AIMessage:
        self.seen.append(list(messages))
        index = len(self.seen)
        if index == 1:
            return AIMessage(content="开始第一阶段评估。", id="pg-ai-1")
        tool_plan = {
            2: ("B1", "pg-call-tool-1"),
            3: ("B2", "pg-call-tool-2"),
            5: ("B3", "pg-call-tool-3"),
        }
        if index in tool_plan:
            batch, call_id = tool_plan[index]
            return AIMessage(
                content="",
                id=f"pg-ai-{index}",
                tool_calls=[
                    {
                        "name": "pg_measure_tool",
                        "args": {"batch": batch},
                        "id": call_id,
                    }
                ],
            )
        derived = [
            str(m.content)
            for m in messages
            if m.additional_kwargs.get("derived_context") is True
        ]
        if derived:
            self.last_context = derived[0]
            return AIMessage(content=derived[0], id=f"pg-ai-{index}")
        return AIMessage(content="未压缩", id=f"pg-ai-{index}")

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=self._step(messages))])

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        message = self._step(messages)
        if message.tool_calls:
            for idx, call in enumerate(message.tool_calls):
                yield ChatGenerationChunk(
                    message=AIMessageChunk(
                        content="",
                        tool_call_chunks=[
                            {
                                "name": call["name"],
                                "args": json.dumps(call["args"], ensure_ascii=False),
                                "id": call["id"],
                                "index": idx,
                                "type": "tool_call_chunk",
                            }
                        ],
                    )
                )
            return
        yield ChatGenerationChunk(
            message=AIMessageChunk(content=str(message.content), id=message.id)
        )


class PgToolStub:
    def __init__(self) -> None:
        self.buried_fact = (
            "检测记录：批次 PG-LOT-88 的剥离强度实测为 27.4 N/mm，标准差 0.31。"
        )
        self.filler = "常规实验背景综述段落，未包含关键数据。" * 4500

    async def invoke(self, args: dict[str, Any], context: Any) -> dict[str, Any]:
        if args.get("batch") == "B1":
            text = self.filler + self.buried_fact + self.filler + self.filler
        else:
            text = self.filler * 2 + "复核批次读数为 61.8 Ω。"
        return {"ok": True, "report": text}


class TestPostgresLedgerEvidenceEndToEnd:
    async def test_slots_refs_hash_and_audit_skeleton_in_postgres(self) -> None:
        bootstrap_pool = AsyncConnectionPool(
            pg_fixtures.make_dsn("public"),
            open=False,
            kwargs={"autocommit": True},
        )
        await bootstrap_pool.open()
        async with bootstrap_pool.connection() as conn:
            await conn.execute("CREATE SCHEMA IF NOT EXISTS runtime_checkpoint")
        await bootstrap_pool.close()
        cp_pool = AsyncConnectionPool(
            pg_fixtures.make_dsn("runtime_checkpoint"),
            open=False,
            kwargs={
                "autocommit": True,
                "row_factory": dict_row,
                "prepare_threshold": 0,
            },
        )
        await cp_pool.open()
        archive_pool = AsyncConnectionPool(
            pg_fixtures.make_dsn("session"),
            open=False,
            kwargs={"autocommit": True, "prepare_threshold": 0},
        )
        await archive_pool.open()
        try:
            checkpointer = AsyncPostgresSaver(cp_pool)
            await checkpointer.setup()
            objects = PgMemoryObjectStore()
            recorder = PostgresArchiveRecorder(archive_pool, objects)
            repo = PostgresProjectionRepository(cp_pool)
            await repo.setup()
            sequence_lookup = PostgresArchiveSequenceLookup(archive_pool)
            content_reader = PostgresArchiveContentReader(archive_pool, objects)

            budget = ContextBudget(max_tokens=4000, tool_output_max_chars=12000)
            model = PgLedgerScriptModel()
            tool = PgToolStub()
            graph = ReActGraph(
                model,
                tools={"pg_measure_tool": tool},
                catalog=ToolCatalog(
                    [
                        ToolDefinition(
                            name="pg_measure_tool",
                            description="measure",
                            args_schema={
                                "type": "object",
                                "properties": {"batch": {"type": "string"}},
                                "required": ["batch"],
                                "additionalProperties": False,
                            },
                            mcp_server="molecule-properties",
                        )
                    ]
                ),
                checkpointer=checkpointer,
                context_budget=budget,
                tool_result_retention=ToolResultRetention(
                    max_result_chars=2000, max_session_chars=8000
                ),
                archive=recorder,
                compaction_config=CompactionConfig(
                    trigger_fraction=0.70, tail_fraction=0.20
                ),
                projection_repository=repo,
                archive_sequence_lookup=sequence_lookup,
                archive_content_reader=content_reader,
            ).compile()
            orchestrator = RunOrchestrator(
                graph, NullEventWriter(), archive=recorder
            )
            session_id = uuid4()
            prompts = [
                "请开展剥离强度与老化评估。",
                "拉伸速率不得超过 50 mm/min。",
                "拉伸速率上限调整为 80 mm/min；只采用 ASTM 标准试样。",
                "请汇总当前有效的测试条件。",
            ]
            for turn, text in enumerate(prompts):
                request = RuntimeRunRequest(
                    session_id=session_id,
                    tenant_id=uuid4(),
                    user_id=uuid4(),
                    session_kind="research_task",
                    message=RuntimeMessage(
                        id=uuid4(),
                        seq=turn + 1,
                        content=[{"type": "text", "text": text}],
                    ),
                    request_id=f"req-pg-led-{turn}",
                    role="member",
                    allowed_tools=["pg_measure_tool"],
                )
                await orchestrator.run(request, f"run-pg-led-{turn}")

            active = await repo.get_active(str(session_id))
            assert active is not None
            assert model.last_context
            assert active.content_text == model.last_context
            text = model.last_context
            assert "## 约束台账" in text
            assert "## 证据摘录" in text
            ledger_section = text.split("## 约束台账", 1)[1].split("\n## ", 1)[0]
            assert "80 mm/min" in ledger_section
            assert "50 mm/min" not in ledger_section
            assert "ASTM" in ledger_section
            assert tool.buried_fact in text
            assert active.algorithm_version == "context-projection-v2"

            async with cp_pool.connection() as conn:
                cursor = await conn.cursor(row_factory=dict_row).execute(
                    "SELECT slot_key, body, record_ids, from_seq, to_seq "
                    "FROM runtime_checkpoint.context_projection_slot "
                    "WHERE projection_id = %(pid)s ORDER BY slot_order",
                    {"pid": active.projection_id},
                )
                slot_rows = await cursor.fetchall()
            slot_keys = {row["slot_key"] for row in slot_rows}
            assert "constraint_ledger" in slot_keys
            assert "evidence" in slot_keys
            assert not any("skeleton" in key for key in slot_keys)

            for row in slot_rows:
                assert row["from_seq"] <= row["to_seq"]
                assert "pg_measure_tool" not in row["body"]

            audit_cursor_conn = cp_pool.connection()
            async with audit_cursor_conn as conn:
                cursor = await conn.cursor(row_factory=dict_row).execute(
                    "SELECT content_text, audit_metadata "
                    "FROM runtime_checkpoint.context_projection "
                    "WHERE projection_id = %(pid)s",
                    {"pid": active.projection_id},
                )
                row = await cursor.fetchone()
            assert row is not None
            assert row["content_text"] == active.content_text
            audit = row["audit_metadata"]
            assert isinstance(audit, dict)
            assert any(
                item["name"] == "pg_measure_tool" for item in audit["tool_skeleton"]
            )
            assert "pg_measure_tool" not in active.content_text

            ref_pairs = re.findall(
                r"raw_record_id=([0-9a-f-]{36}),\s*sequence=(\d+)", text
            )
            assert len(ref_pairs) >= 4
            async with archive_pool.connection() as conn:
                cursor = await conn.cursor(row_factory=dict_row).execute(
                    "SELECT id, sequence FROM session.raw_archive_record "
                    "WHERE session_id = %(sid)s AND kind <> 'model.request'",
                    {"sid": session_id},
                )
                archive_rows = await cursor.fetchall()
            seq_by_id = {
                str(item["id"]): int(item["sequence"]) for item in archive_rows
            }
            for raw_id, seq in ref_pairs:
                assert seq_by_id.get(raw_id) == int(seq)

            all_archived = await recorder.list_records(session_id)
            compacted_events = [
                r for r in all_archived if r.kind == "context.compacted"
            ]
            assert compacted_events
            latest_event = compacted_events[-1]
            assert latest_event.payload["algorithm_version"] == "context-projection-v2"
            assert latest_event.payload["content_hash"] == active.content_hash or any(
                e.payload["content_hash"] == active.content_hash
                for e in compacted_events
            )
        finally:
            await cp_pool.close()
            await archive_pool.close()
