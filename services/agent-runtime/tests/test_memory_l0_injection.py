from __future__ import annotations

import logging
import os
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.checkpoint.memory import InMemorySaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from runtime.app.archive import InMemoryArchiveRecorder
from runtime.app.archive.capture import ArchiveCapture
from runtime.app.config import Settings
from runtime.app.context import ContextBudget
from runtime.app.context_assembly import PromptAssembler
from runtime.app.events import NullEventWriter
from runtime.app.graph import ReActGraph
from runtime.app.memory.card import MemoryCard, MemoryCardDraft
from runtime.app.memory.l0 import MemoryL0Layout, MemoryL0Reader
from runtime.app.memory.migrations import PostgresMemoryMigrator
from runtime.app.skills.activation import SkillActivationCommands
from runtime.app.skills.catalog import ToolCatalog
from runtime.app.skills.prompt import AgentPromptBuilder
from runtime.app.skills.registry import SkillRegistry
from test_runtime_memory_tools import MemoryHarness, MemoryTestRuntime
from testsupport.compaction_fakes import ScriptedCompactionModel

L0_BLOCK = (
    '<memory_l0 version="0123456789abcdef" snapshot="'
    "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
    '" source="agent_summary" readonly="true">\n'
    "只读自动注入，Agent 摘要非原始事实；"
    "核对事实请用 memory_search / memory_read 查阅原始记录。\n"
    '- kind=goal key="goal/main" version=2 pinned=true '
    "refs=[11111111-2222-3333-4444-555555555555]\n"
    "验证低温电解液添加剂配比\n"
    "</memory_l0>"
)


class MemoryL0TestFixtures:
    """Owns the runtime_memory test pool shared by L0 injection integration tests."""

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
            kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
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


_L0_FIXTURES = MemoryL0TestFixtures()
memory_runtime = _L0_FIXTURES.runtime


class StubL0Source:
    def __init__(self, block: str | None) -> None:
        self.block = block
        self.calls: list[tuple[UUID, UUID]] = []

    async def render(self, *, tenant_id: UUID, session_id: UUID) -> str | None:
        self.calls.append((tenant_id, session_id))
        return self.block


class FaultingL0Source:
    def __init__(self, error: Exception | None = None, result: Any = None) -> None:
        self._error = error
        self._result = result

    async def render(self, *, tenant_id: UUID, session_id: UUID) -> str | None:
        if self._error is not None:
            raise self._error
        return self._result


class StubCardRepository:
    def __init__(self, cards: list[MemoryCard]) -> None:
        self._cards = cards

    async def pinned_cards(self, *, tenant_id: UUID, session_id: UUID) -> list[MemoryCard]:
        return list(self._cards)


class L0CardFactory:
    def card(
        self,
        *,
        key: str,
        kind: str,
        value: str,
        pinned: bool = True,
    ) -> MemoryCard:
        draft = MemoryCardDraft.parse(
            key=key,
            kind=kind,
            value=value,
            refs=[str(uuid4())],
            pinned=pinned,
        )
        card = MemoryCard.active_from_draft(
            draft=draft,
            card_id=uuid4(),
            tenant_id=uuid4(),
            session_id=uuid4(),
            version=1,
            author_user_id=uuid4(),
            actor_kind="main_assistant",
            actor_id="main",
            actor_role="member",
            created_at=datetime(2026, 1, 2, tzinfo=UTC),
        )
        return card


L0_CARDS = L0CardFactory()


class TestPromptAssemblerMemoryL0:
    @staticmethod
    def _assembler(
        source: Any | None,
        budget: ContextBudget | None = None,
    ) -> PromptAssembler:
        skills = SkillRegistry.default()
        context_budget = budget or ContextBudget(max_tokens=8000, tool_output_max_chars=12000)
        return PromptAssembler(
            ToolCatalog([]),
            SkillActivationCommands(skills),
            AgentPromptBuilder(skills),
            context_budget,
            ArchiveCapture(InMemoryArchiveRecorder()),
            l0_source=source,
        )

    @staticmethod
    def _state() -> dict[str, Any]:
        return {
            "tenant_id": str(uuid4()),
            "session_id": str(uuid4()),
            "user_id": str(uuid4()),
            "request_id": "req-memory-l0-1",
            "run_id": "run-memory-l0-1",
            "actor_kind": "main_assistant",
            "actor_id": "main",
            "active_skills": [],
            "available_skills": [],
            "messages": [HumanMessage(content="当前研发问题", id="msg-1")],
        }

    async def test_no_source_omits_block_and_base_prompt_is_unchanged(self) -> None:
        assembler = self._assembler(None)
        state = self._state()

        assembly = await assembler.assemble(state, assembler.schemas_for(state))

        assert "<memory_l0" not in assembly.system_prompt
        assert "<hot_note_l0" not in assembly.system_prompt
        assert assembly.system_prompt == assembler.system_block(state)

    async def test_injects_memory_l0_block_at_front_of_system_prompt(self) -> None:
        source = StubL0Source(L0_BLOCK)
        assembler = self._assembler(source)
        state = self._state()
        before_messages = list(state["messages"])

        assembly = await assembler.assemble(state, assembler.schemas_for(state))

        prompt = assembly.system_prompt
        assert prompt.startswith("<memory_l0 ")
        assert prompt.count("<memory_l0") == 1
        assert prompt.index("<memory_l0") < prompt.index("你是电池化工智能工作台")
        assert L0_BLOCK in prompt
        assert "</memory_l0>" in prompt
        assert isinstance(assembly.input_messages[0], SystemMessage)
        assert assembly.input_messages[0].content == prompt
        assert source.calls == [
            (UUID(str(state["tenant_id"])), UUID(str(state["session_id"])))
        ]
        assert assembly.messages == before_messages
        assert state["messages"] == before_messages

    async def test_source_block_is_injected_without_l0_budget_truncation(self) -> None:
        oversized = L0_BLOCK.replace(
            "验证低温电解液添加剂配比", "关键目标句" + "长" * 3000
        )
        budget = ContextBudget(max_tokens=20000, tool_output_max_chars=12000)
        assembler = self._assembler(StubL0Source(oversized), budget=budget)

        assembly = await assembler.assemble(self._state(), [])

        assert oversized in assembly.system_prompt
        assert "长" * 3000 in assembly.system_prompt

    @pytest.mark.parametrize(
        "error",
        [
            ConnectionError("database connection lost"),
            PermissionError("permission denied for table memory_card"),
            ValueError("invalid stored memory card kind"),
        ],
    )
    async def test_source_exceptions_warn_and_omit_block(
        self, error: Exception, caplog: pytest.LogCaptureFixture
    ) -> None:
        assembler = self._assembler(FaultingL0Source(error=error))
        state = self._state()

        with caplog.at_level(logging.WARNING, logger="runtime.app.execution.model_turn"):
            assembly = await assembler.assemble(state, assembler.schemas_for(state))

        assert assembly.system_prompt == assembler.system_block(state)
        assert "<memory_l0" not in assembly.system_prompt
        assert any(record.levelno == logging.WARNING for record in caplog.records)

    @pytest.mark.parametrize(
        "result",
        [
            {"unexpected": "mapping"},
            "   ",
        ],
    )
    async def test_invalid_source_result_warns_and_omits_block(
        self, result: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        assembler = self._assembler(FaultingL0Source(result=result))
        state = self._state()

        with caplog.at_level(logging.WARNING, logger="runtime.app.execution.model_turn"):
            assembly = await assembler.assemble(state, assembler.schemas_for(state))

        assert assembly.system_prompt == assembler.system_block(state)
        assert "<memory_l0" not in assembly.system_prompt
        assert any(record.levelno == logging.WARNING for record in caplog.records)

    async def test_malformed_card_content_warns_and_omits_block(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        valid = L0_CARDS.card(key="goal/main", kind="goal", value="目标")
        malformed = replace(valid, kind="not-a-kind")  # type: ignore[arg-type]
        reader = MemoryL0Reader(
            StubCardRepository([malformed]),
            MemoryL0Layout(max_tokens=2000),
        )
        assembler = self._assembler(reader)
        state = self._state()

        with caplog.at_level(logging.WARNING, logger="runtime.app.execution.model_turn"):
            assembly = await assembler.assemble(state, assembler.schemas_for(state))

        assert assembly.system_prompt == assembler.system_block(state)
        assert "<memory_l0" not in assembly.system_prompt
        assert any(record.levelno == logging.WARNING for record in caplog.records)

    async def test_model_turn_completes_with_base_prompt_when_l0_fails(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        session_id = uuid4()
        tenant_id = uuid4()
        state = {
            "session_id": str(session_id),
            "tenant_id": str(tenant_id),
            "user_id": str(uuid4()),
            "request_id": "req-l0-fault-run",
            "run_id": "run-l0-fault-run",
            "actor_kind": "main_assistant",
            "actor_id": "main",
            "active_skills": [],
            "available_skills": [],
            "messages": [HumanMessage(content="继续实验分析", id="msg-l0-run")],
        }
        control_model = ScriptedCompactionModel(
            default_reply="基准回复", reply_id_prefix="ai-l0-c"
        )
        control_graph = ReActGraph(
            control_model,
            tools={},
            catalog=ToolCatalog([]),
            checkpointer=InMemorySaver(),
            context_budget=ContextBudget(max_tokens=8000),
            archive=InMemoryArchiveRecorder(),
            events=NullEventWriter(),
            l0_source=None,
        ).compile()
        control_result = await control_graph.ainvoke(
            dict(state), config={"configurable": {"thread_id": str(session_id)}}
        )
        expected_system = control_model.seen[0][0].content
        assert isinstance(expected_system, str) and "<memory_l0" not in expected_system

        model = ScriptedCompactionModel(default_reply="容错完成", reply_id_prefix="ai-l0-ok")
        graph = ReActGraph(
            model,
            tools={},
            catalog=ToolCatalog([]),
            checkpointer=InMemorySaver(),
            context_budget=ContextBudget(max_tokens=8000),
            archive=InMemoryArchiveRecorder(),
            events=NullEventWriter(),
            l0_source=FaultingL0Source(error=ConnectionError("memory db down")),
        ).compile()

        with caplog.at_level(logging.WARNING, logger="runtime.app.execution.model_turn"):
            result = await graph.ainvoke(
                dict(state), config={"configurable": {"thread_id": str(session_id)}}
            )

        assert len(model.seen) == 1
        assert isinstance(model.seen[0][0], SystemMessage)
        assert model.seen[0][0].content == expected_system
        assert "<memory_l0" not in str(model.seen[0][0].content)
        assert result["messages"][-1].content == "容错完成"
        assert control_result["messages"][-1].content == "基准回复"
        assert any(record.levelno == logging.WARNING for record in caplog.records)

    async def test_prompt_and_catalog_describe_l0_injection_and_card_tools(self) -> None:
        prompt = AgentPromptBuilder(SkillRegistry.default()).build({})
        assert "自动注入" in prompt and "只读" in prompt
        assert "memory_write" in prompt
        assert "memory_hot_note_update" not in prompt
        assert "memory_index_create" not in prompt
        assert "memory_archive_search" not in prompt

        schemas = {item["name"]: item for item in ToolCatalog.default().tool_schemas()}
        assert "Agent 摘要" in schemas["memory_write"]["description"]
        assert "memory_hot_note_read" not in schemas
        assert {
            "memory_search",
            "memory_read",
            "memory_query",
            "memory_write",
            "memory_forget",
        } <= set(schemas)


class TestMemoryL0RuntimeInjection:
    async def test_reads_active_pinned_cards_in_kind_order_and_omits_others(
        self, memory_runtime: MemoryTestRuntime
    ) -> None:
        runtime = memory_runtime.memory()
        harness = MemoryHarness(runtime)
        tenant_id, user_id, session_id = await memory_runtime.create_session()
        record_id = await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=1,
            content="原始事实：低温电解液配方记录",
        )
        context = MemoryTestRuntime.context(tenant_id, user_id, session_id)
        writes = [
            ("note/z", "note", "备注正文：保存查询语法", True),
            ("goal/main", "goal", "目标正文：验证低温电解液添加剂配比", True),
            ("question/q", "question", "问题正文：循环寿命是否达标", True),
            ("hotspot/h", "hotspot", "热点正文：添加剂 A 浓度", True),
            ("bookmark/b", "bookmark", "书签正文：不注入 L0", False),
        ]
        for key, kind, value, pinned in writes:
            result = await harness.write(
                context,
                {
                    "key": key,
                    "kind": kind,
                    "value": value,
                    "refs": [str(record_id)],
                    "pinned": pinned,
                },
            )
            assert result["ok"] is True

        block = await runtime.l0_source.render(
            tenant_id=tenant_id, session_id=session_id
        )
        assert block is not None
        assert block.startswith("<memory_l0 ")
        assert 'source="agent_summary"' in block
        assert 'readonly="true"' in block
        assert "只读自动注入" in block
        assert "Agent 摘要非原始事实" in block
        assert f"refs=[{record_id}]" in block
        positions = [
            block.index(marker)
            for marker in (
                "目标正文：验证低温电解液添加剂配比",
                "热点正文：添加剂 A 浓度",
                "问题正文：循环寿命是否达标",
                "备注正文：保存查询语法",
            )
        ]
        assert positions == sorted(positions)
        assert "书签正文：不注入 L0" not in block

        forgotten = await harness.forget(context, {"key": "hotspot/h"})
        assert forgotten["ok"] is True
        updated = await runtime.l0_source.render(
            tenant_id=tenant_id, session_id=session_id
        )
        assert updated is not None
        assert "热点正文：添加剂 A 浓度" not in updated
        assert "目标正文：验证低温电解液添加剂配比" in updated

        assembler = PromptAssembler(
            ToolCatalog([]),
            SkillActivationCommands(SkillRegistry.default()),
            AgentPromptBuilder(SkillRegistry.default()),
            ContextBudget(max_tokens=8000, tool_output_max_chars=12000),
            ArchiveCapture(InMemoryArchiveRecorder()),
            l0_source=runtime.l0_source,
        )
        state = {
            "tenant_id": str(tenant_id),
            "session_id": str(session_id),
            "user_id": str(user_id),
            "request_id": "req-l0-pg",
            "run_id": "run-l0-pg",
            "actor_kind": "main_assistant",
            "actor_id": "main",
            "active_skills": [],
            "available_skills": [],
            "messages": [HumanMessage(content="继续研发任务", id="msg-l0-pg")],
        }
        assembly = await assembler.assemble(state, assembler.schemas_for(state))
        assert assembly.system_prompt.startswith("<memory_l0 ")
        assert "目标正文：验证低温电解液添加剂配比" in assembly.system_prompt
        assert "书签正文：不注入 L0" not in assembly.system_prompt

    async def test_no_cards_renders_no_l0_block(
        self, memory_runtime: MemoryTestRuntime
    ) -> None:
        runtime = memory_runtime.memory()
        tenant_id, user_id, session_id = await memory_runtime.create_session()
        record_id = await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=1,
            content="只有未 pinned 卡片的会话",
        )
        context = MemoryTestRuntime.context(tenant_id, user_id, session_id)
        result = await MemoryHarness(runtime).write(
            context,
            {
                "key": "bookmark/only",
                "kind": "bookmark",
                "value": "不注入",
                "refs": [str(record_id)],
                "pinned": False,
            },
        )
        assert result["ok"] is True
        assert (
            await runtime.l0_source.render(
                tenant_id=tenant_id, session_id=session_id
            )
            is None
        )

    async def test_pinned_write_over_l0_budget_is_rejected(
        self, memory_runtime: MemoryTestRuntime
    ) -> None:
        runtime = memory_runtime.memory(l0_max_tokens=30)
        harness = MemoryHarness(runtime)
        tenant_id, user_id, session_id = await memory_runtime.create_session()
        record_id = await memory_runtime.add_record(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            sequence=1,
            content="超预算写入的原始记录",
        )
        context = MemoryTestRuntime.context(tenant_id, user_id, session_id)
        result = await harness.write(
            context,
            {
                "key": "note/huge",
                "kind": "note",
                "value": "长" * 500,
                "refs": [str(record_id)],
                "pinned": True,
            },
        )
        assert result["ok"] is False
        assert result["error"]["code"] == "PINNED_BUDGET_EXCEEDED"
        assert (
            await runtime.l0_source.render(
                tenant_id=tenant_id, session_id=session_id
            )
            is None
        )
