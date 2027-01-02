from __future__ import annotations

import os
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any
from uuid import UUID

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from runtime.app.archive import InMemoryArchiveRecorder
from runtime.app.config import Settings
from runtime.app.graph import ReActGraph
from runtime.app.llm import ScriptedToolModel
from runtime.app.memory.migrations import PostgresMemoryMigrator
from runtime.app.memory.runtime_memory import RuntimeMemory
from runtime.app.memory.tools import MemoryForgetTool, MemoryWriteTool
from runtime.app.runner import RunOrchestrator
from sextans.contracts import (
    RuntimeMessage,
    RuntimeRunRequest,
    SSEEventType,
)
from test_runtime_memory_tools import MemoryTestRuntime


class RecordingEvents:
    def __init__(self) -> None:
        self.items: list[tuple[SSEEventType, dict[str, Any]]] = []

    async def emit(self, session_id, event_type, data) -> str:
        self.items.append((event_type, data))
        return str(len(self.items))

    def of_type(self, event_type: SSEEventType) -> list[dict[str, Any]]:
        return [data for kind, data in self.items if kind is event_type]


class MemoryCardEventFixtures:
    @pytest.fixture
    async def runtime(self) -> AsyncIterator[MemoryTestRuntime]:
        settings = Settings.from_env()
        base = settings.database_url.replace(
            "/sextans", "/" + os.environ["POSTGRES_TEST_DB"]
        )
        test_settings = replace(settings, database_url=base)
        pool = AsyncConnectionPool(
            test_settings.conninfo("runtime_checkpoint"),
            open=False,
            kwargs={
                "autocommit": True,
                "prepare_threshold": 0,
                "row_factory": dict_row,
            },
        )
        archive_pool = AsyncConnectionPool(
            test_settings.conninfo("session"),
            open=False,
            kwargs={"autocommit": True, "prepare_threshold": 0},
        )
        await pool.open()
        await archive_pool.open()
        try:
            await PostgresMemoryMigrator(pool).migrate()
            yield MemoryTestRuntime(pool, archive_pool)
        finally:
            await pool.close()
            await archive_pool.close()


_EVENTS_FIXTURES = MemoryCardEventFixtures()
memory_runtime = _EVENTS_FIXTURES.runtime


class MemoryCardEventScenario:
    """Runs one real memory tool call through the thin ReAct loop."""

    def __init__(self, runtime: MemoryTestRuntime, memory: RuntimeMemory) -> None:
        self.runtime = runtime
        self.memory = memory

    async def run(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        session_id: UUID,
        turns: list[AIMessage],
    ) -> tuple[RecordingEvents, InMemoryArchiveRecorder]:
        events = RecordingEvents()
        archive = InMemoryArchiveRecorder()
        model = ScriptedToolModel(turns=turns)
        graph = ReActGraph(
            model,
            tools={
                "memory_write": MemoryWriteTool(self.memory),
                "memory_forget": MemoryForgetTool(self.memory),
            },
            checkpointer=InMemorySaver(),
            events=events,
            archive=archive,
        ).compile()
        request = RuntimeRunRequest(
            session_id=session_id,
            tenant_id=tenant_id,
            user_id=user_id,
            session_kind="research_task",
            message=RuntimeMessage(
                id=UUID("0190f000-0000-7000-8000-000000000004"),
                seq=1,
                content=[{"type": "text", "text": "维护记忆"}],
            ),
            request_id="memory-card-request",
            role="member",
        )
        await RunOrchestrator(graph, events, archive=archive).run(request, "memory-card-run")
        return events, archive


class TestMemoryCardEvents:
    async def test_memory_write_and_forget_emit_card_events_with_card_payloads(
        self, memory_runtime: MemoryTestRuntime
    ) -> None:
        tenant_id, user_id, session_id = await memory_runtime.create_session()
        record_id = await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=1,
            content="配方配比依据：溶剂 70%，盐 15%。",
        )
        scenario = MemoryCardEventScenario(memory_runtime, memory_runtime.memory())
        events, _archive = await scenario.run(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            turns=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "memory_write",
                            "args": {
                                "key": "goal/main",
                                "kind": "goal",
                                "value": "验证低温配方",
                                "refs": [str(record_id)],
                                "tags": ["配方"],
                                "pinned": True,
                            },
                            "id": "write-call",
                        }
                    ],
                ),
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "memory_forget",
                            "args": {"key": "goal/main"},
                            "id": "forget-call",
                        }
                    ],
                ),
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "memory_forget",
                            "args": {"key": "goal/main"},
                            "id": "repeat-forget-call",
                        }
                    ],
                ),
                AIMessage(content="已维护记忆卡片。"),
            ],
        )

        written = events.of_type(SSEEventType.MEMORY_CARD_WRITTEN)
        assert len(written) == 1
        assert written[0]["tenant_id"] == str(tenant_id)
        assert written[0]["superseded_card_id"] is None
        card = written[0]["card"]
        assert card["key"] == "goal/main"
        assert card["kind"] == "goal"
        assert card["value"] == "验证低温配方"
        assert card["pinned"] is True
        assert card["refs"] == [str(record_id)]
        assert card["tags"] == ["配方"]
        assert card["session_id"] == str(session_id)
        assert card["tenant_id"] == str(tenant_id)
        assert written[0]["actor"] == {"kind": "main_assistant", "id": "main"}

        tombstoned = events.of_type(SSEEventType.MEMORY_CARD_TOMBSTONED)
        assert len(tombstoned) == 1
        tombstone = tombstoned[0]["card"]
        assert tombstone["key"] == "goal/main"
        assert tombstone["state"] == "tombstoned"
        assert tombstone["value"] is None
        assert tombstone["pinned"] is False
        assert tombstoned[0]["forgotten_card_id"] == card["card_id"]

    async def test_rewriting_the_same_key_reports_the_superseded_card(
        self, memory_runtime: MemoryTestRuntime
    ) -> None:
        tenant_id, user_id, session_id = await memory_runtime.create_session()
        record_id = await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=1,
            content="基础原始记录",
        )
        scenario = MemoryCardEventScenario(memory_runtime, memory_runtime.memory())

        def write_turn(value: str, call_id: str) -> AIMessage:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "memory_write",
                        "args": {
                            "key": "note/plan",
                            "kind": "note",
                            "value": value,
                            "refs": [str(record_id)],
                        },
                        "id": call_id,
                    }
                ],
            )

        events, _archive = await scenario.run(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            turns=[
                write_turn("第一版计划", "write-1"),
                write_turn("第二版计划", "write-2"),
                AIMessage(content="已更新计划。"),
            ],
        )

        written = events.of_type(SSEEventType.MEMORY_CARD_WRITTEN)
        assert [item["card"]["value"] for item in written] == ["第一版计划", "第二版计划"]
        assert written[1]["superseded_card_id"] == written[0]["card"]["card_id"]
        assert written[1]["card"]["pinned"] is False
        assert not events.of_type(SSEEventType.MEMORY_CARD_TOMBSTONED)

    async def test_rejected_memory_tool_call_emits_no_card_event(
        self, memory_runtime: MemoryTestRuntime
    ) -> None:
        tenant_id, user_id, session_id = await memory_runtime.create_session()
        scenario = MemoryCardEventScenario(memory_runtime, memory_runtime.memory())
        events, _archive = await scenario.run(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            turns=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "memory_write",
                            "args": {
                                "key": "note/dangling",
                                "kind": "note",
                                "value": "悬空引用",
                                "refs": ["0190f000-0000-7000-8000-0000000000ff"],
                            },
                            "id": "dangling-call",
                        }
                    ],
                ),
                AIMessage(content="写入被拒绝。"),
            ],
        )

        assert not events.of_type(SSEEventType.MEMORY_CARD_WRITTEN)
        completed = events.of_type(SSEEventType.TOOL_CALL_COMPLETED)
        assert completed[0]["status"] == "error"
        assert completed[0]["output"]["ok"] is False
