from __future__ import annotations

import asyncio
import json
import re
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    BaseMessage,
    HumanMessage,
    ToolMessage,
)
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import Field
from runtime.app.archive import InMemoryArchiveRecorder
from runtime.app.archive.model import ArchiveActor, ArchiveRecord
from runtime.app.compaction.model import (
    CompactionConfig,
    CompactionScope,
    ProjectionBuildInput,
)
from runtime.app.compaction.projection import ProjectionBuilder
from runtime.app.compaction.repository import InMemoryProjectionRepository
from runtime.app.context import ContextBudget, ToolResultRetention
from runtime.app.events import NullEventWriter
from runtime.app.graph import ReActGraph
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.catalog import ToolCatalog, ToolDefinition


class LedgerProbeModel(BaseChatModel):
    """Scripted model recording prompts and echoing evidence markers found in context."""

    turns: list[AIMessage] = Field(default_factory=list)
    seen: list[list[BaseMessage]] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "ledger-probe-model"

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self

    def _next(self, messages: list[BaseMessage]) -> AIMessage:
        self.seen.append(list(messages))
        if self.turns:
            return self.turns.pop(0)
        return AIMessage(content="已收到", id=f"ledger-ai-{len(self.seen)}")

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        message = self._next(messages)
        return ChatResult(generations=[ChatGeneration(message=message)])

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        message = self._next(messages)
        if message.tool_calls:
            for index, call in enumerate(message.tool_calls):
                yield ChatGenerationChunk(
                    message=AIMessageChunk(
                        content="",
                        tool_call_chunks=[
                            {
                                "name": call["name"],
                                "args": json.dumps(call["args"], ensure_ascii=False),
                                "id": call["id"],
                                "index": index,
                                "type": "tool_call_chunk",
                            }
                        ],
                    )
                )
            return
        yield ChatGenerationChunk(
            message=AIMessageChunk(content=str(message.content), id=message.id)
        )


class ProjectionRunHarness:
    """Runtime run-seam fixture for deterministic projection behavior tests."""

    def __init__(
        self,
        *,
        max_tokens: int = 6000,
        tool_output_max_chars: int = 12000,
        trigger_fraction: float = 0.70,
        tail_fraction: float = 0.20,
        turns: list[AIMessage] | None = None,
        catalog: ToolCatalog | None = None,
        tools: dict[str, Any] | None = None,
    ) -> None:
        self.archive = InMemoryArchiveRecorder()
        self.repo = InMemoryProjectionRepository()
        self.budget = ContextBudget(
            max_tokens=max_tokens, tool_output_max_chars=tool_output_max_chars
        )
        self.model = LedgerProbeModel(turns=list(turns or []))
        self.compiled = ReActGraph(
            self.model,
            tools=tools,
            catalog=catalog or ToolCatalog([]),
            checkpointer=InMemorySaver(),
            context_budget=self.budget,
            archive=self.archive,
            compaction_config=CompactionConfig(
                trigger_fraction=trigger_fraction, tail_fraction=tail_fraction
            ),
            projection_repository=self.repo,
        ).compile()
        self.orchestrator = RunOrchestrator(
            self.compiled, NullEventWriter(), archive=self.archive
        )

    @staticmethod
    def state(session_id: UUID, messages: list[BaseMessage]) -> dict[str, Any]:
        return {
            "messages": messages,
            "session_id": str(session_id),
            "tenant_id": str(uuid4()),
            "user_id": str(uuid4()),
            "run_id": "run-projection-test",
            "request_id": "req-projection-test",
            "actor_kind": "main_assistant",
            "actor_id": "main",
            "active_skills": [],
            "available_skills": [],
        }

    @staticmethod
    def filler(index: int, repeat: int = 24) -> str:
        return f"补充背景段第{index}节：" + ("材料表征讨论与常规记录整理" * repeat)

    async def run_and_projection(
        self, session_id: UUID, messages: list[BaseMessage]
    ) -> tuple[str, list[Any]]:
        thread_id = str(session_id)
        await self.compiled.ainvoke(
            self.state(session_id, messages),
            config={"configurable": {"thread_id": thread_id}},
        )
        sent = self.model.seen[-1]
        derived = [
            m for m in sent if m.additional_kwargs.get("derived_context") is True
        ]
        assert len(derived) == 1, "expected a single derived projection message"
        return str(derived[0].content), sent


class TestConstraintLedgerProjection:
    async def test_ledger_keeps_latest_slot_values_and_refs_for_covered_history(
        self,
    ) -> None:
        harness = ProjectionRunHarness(max_tokens=6000)
        session_id = uuid4()
        history: list[BaseMessage] = [
            HumanMessage(content="请开展耐候涂层配方的研发讨论。", id="proj-open"),
            HumanMessage(
                content="固化温度不得超过 60 度。", id="proj-temp-old"
            ),
            HumanMessage(
                content="只允许使用无卤阻燃剂。", id="proj-halogen"
            ),
        ]
        for index in range(4):
            history.append(
                HumanMessage(
                    content=harness.filler(index), id=f"proj-fill-a-{index}"
                )
            )
            history.append(
                AIMessage(
                    content="已记录该段背景资料。" * 6,
                    id=f"proj-fill-ai-a-{index}",
                )
            )
        history.extend(
            [
                HumanMessage(
                    content="固化温度上限调整为 85 度。", id="proj-temp-new"
                ),
                HumanMessage(
                    content="研发目标：通过 1000 小时盐雾测试。", id="proj-goal"
                ),
                AIMessage(
                    content="已确认结论：底漆与面漆配比定为 2:1。",
                    id="proj-decision",
                ),
            ]
        )
        for index in range(10):
            history.append(
                HumanMessage(
                    content=harness.filler(index + 10, repeat=32),
                    id=f"proj-fill-b-{index}",
                )
            )
        history.append(
            HumanMessage(content="现在汇总当前可行的配方方向。", id="proj-latest")
        )

        text, sent = await harness.run_and_projection(session_id, history)

        projection_message = next(
            m for m in sent if m.additional_kwargs.get("derived_context") is True
        )
        tail_ids = {
            m.id for m in sent[sent.index(projection_message) + 1 :] if m.id
        }
        covered_ids = {
            "proj-temp-old",
            "proj-halogen",
            "proj-temp-new",
            "proj-goal",
            "proj-decision",
        }
        assert covered_ids.isdisjoint(tail_ids)

        assert "## 约束台账" in text
        ledger_section = text.split("## 约束台账", 1)[1].split("\n## ", 1)[0]
        assert "固化温度" in ledger_section
        assert "85 度" in ledger_section
        assert "60 度" not in ledger_section
        assert "60 度" not in text
        assert "无卤阻燃剂" in ledger_section
        assert "底漆与面漆配比" in ledger_section
        assert "2:1" in ledger_section
        assert "1000 小时盐雾测试" in ledger_section

        ledger_refs = re.findall(
            r"raw_record_id=([0-9a-f-]{36}),\s*sequence=(\d+)", ledger_section
        )
        assert len(ledger_refs) >= 4
        archived = await harness.archive.list_records(session_id)
        by_id = {record.id: record for record in archived}
        for raw_id, sequence in ledger_refs:
            record = by_id.get(UUID(raw_id))
            assert record is not None, f"ledger ref {raw_id} must resolve to raw archive"
            assert record.sequence == int(sequence)
            assert record.kind != "model.request"

        active = await harness.repo.get_active(str(session_id))
        assert active is not None
        slots = await harness.repo.slots_for(active.projection_id)
        ledger_slots = [s for s in slots if s.slot_key == "constraint_ledger"]
        assert len(ledger_slots) == 1
        assert ledger_slots[0].record_ids


class DerivedContextReaderModel(BaseChatModel):
    """Scripted model that calls a tool once, then answers from derived context."""

    prompts_seen: int = 0
    last_context: str = ""
    call_tool: bool = True

    @property
    def _llm_type(self) -> str:
        return "derived-context-reader-model"

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self

    def _answer(self, messages: list[BaseMessage]) -> AIMessage:
        self.prompts_seen += 1
        if self.call_tool and self.prompts_seen <= 2:
            batch = self.prompts_seen
            return AIMessage(
                content="",
                id=f"reader-call-{batch}",
                tool_calls=[
                    {
                        "name": "search_compounds",
                        "args": {"query": f"batch-{batch}"},
                        "id": f"call-buried-{batch}",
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
            return AIMessage(
                content=derived[0], id=f"reader-answer-{self.prompts_seen}"
            )
        return AIMessage(
            content="尚未压缩", id=f"reader-plain-{self.prompts_seen}"
        )

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=self._answer(messages))])

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        message = self._answer(messages)
        if message.tool_calls:
            for index, call in enumerate(message.tool_calls):
                yield ChatGenerationChunk(
                    message=AIMessageChunk(
                        content="",
                        tool_call_chunks=[
                            {
                                "name": call["name"],
                                "args": json.dumps(call["args"], ensure_ascii=False),
                                "id": call["id"],
                                "index": index,
                                "type": "tool_call_chunk",
                            }
                        ],
                    )
                )
            return
        yield ChatGenerationChunk(
            message=AIMessageChunk(content=str(message.content), id=message.id)
        )


class BuriedEvidenceTool:
    """Returns a tool payload with factual evidence buried past all preview caps."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload
        self.calls: list[dict[str, Any]] = []

    async def invoke(self, args: dict[str, Any], context: Any) -> dict[str, Any]:
        self.calls.append(dict(args))
        if str(args.get("query")) == "batch-1":
            return self._payload
        return {
            "ok": True,
            "report_text": "后续常规背景段落记录" * 8000 + "后期补充读数为 55.2%。",
        }


class TestEvidenceAndDeterminism:
    async def test_buried_tool_and_message_evidence_survives_tool_loop_compaction(
        self,
    ) -> None:
        buried_one = "检测记录：批次 LOT-992 的实测含水率为 13.7%，平行样偏差为 0.08%。"
        buried_two = "文献实测：参比涂层经 200 小时紫外老化后光泽保持率为 81.6%。"
        filler_block = "常规背景综述内容" * 3000  # 24,000 chars per block
        big_blob = (
            filler_block * 3
            + buried_one
            + filler_block
            + buried_two
            + filler_block
        )
        payload = {"ok": True, "report_text": big_blob}
        assert len(big_blob) > 100_000

        budget = ContextBudget(max_tokens=12000, tool_output_max_chars=12000)
        archive = InMemoryArchiveRecorder()
        repo = InMemoryProjectionRepository()
        catalog = ToolCatalog(
            [
                ToolDefinition(
                    name="search_compounds",
                    description="search",
                    args_schema={
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                        "required": ["query"],
                        "additionalProperties": False,
                    },
                    mcp_server="compound",
                )
            ]
        )
        model = DerivedContextReaderModel()
        graph = ReActGraph(
            model,
            tools={"search_compounds": BuriedEvidenceTool(payload)},
            catalog=catalog,
            checkpointer=InMemorySaver(),
            context_budget=budget,
            tool_result_retention=ToolResultRetention(
                max_result_chars=2000, max_session_chars=8000
            ),
            archive=archive,
            compaction_config=CompactionConfig(
                trigger_fraction=0.70, tail_fraction=0.20
            ),
            projection_repository=repo,
        ).compile()

        session_id = uuid4()
        thread_id = str(session_id)
        history: list[BaseMessage] = [
            HumanMessage(content="请分析涂层耐候老化数据。", id="ev-open"),
            HumanMessage(
                content="储存温度不得超过 15 度。", id="ev-temp-old"
            ),
            AIMessage(
                content="前期中试汇总：催化剂 ZK-4 的实测加入量为 1.8 g/kg。",
                id="ev-ai-msg",
            ),
        ]
        for index in range(18):
            history.append(
                HumanMessage(
                    content=f"背景轮次记录 {index}：" + "常规讨论段落整理" * 40,
                    id=f"ev-fill-{index}",
                )
            )
        history.append(
            HumanMessage(
                content="储存温度上限调整为 25 度。", id="ev-temp-new"
            )
        )
        # Note: keep the updated constraint inside covered history by appending more filler.
        for index in range(12):
            history.append(
                HumanMessage(
                    content=f"后续背景段落 {index}：" + "常规过程说明汇总" * 40,
                    id=f"ev-post-{index}",
                )
            )

        state = {
            "messages": history,
            "session_id": str(session_id),
            "tenant_id": str(uuid4()),
            "user_id": str(uuid4()),
            "run_id": "run-ev",
            "request_id": "req-ev",
            "actor_kind": "main_assistant",
            "actor_id": "main",
            "active_skills": [],
            "available_skills": [],
            "allowed_tools": ["search_compounds"],
        }
        await graph.aupdate_state(
            {"configurable": {"thread_id": thread_id}}, state, as_node="__start__"
        )
        result = await graph.ainvoke(
            {
                "messages": [
                    HumanMessage(content="继续分析该批次。", id="ev-trigger")
                ]
            },
            config={"configurable": {"thread_id": thread_id}},
        )

        assert model.last_context, "expected compaction before a model call"
        prompt_text = model.last_context
        # The reader model echoed the derived context it actually received.
        final_answer = str(result["messages"][-1].content)
        assert "储存温度" in final_answer
        assert "25 度" in final_answer
        assert "15 度" not in final_answer
        assert buried_one in final_answer
        assert buried_two in final_answer
        assert "1.8 g/kg" in final_answer
        assert "from_seq=" in prompt_text and "to_seq=" in prompt_text
        assert "memory_archive_search" in prompt_text
        assert "memory_archive_read" in prompt_text
        assert "memory_archive_window" in prompt_text

        snapshot = await graph.aget_state(
            {"configurable": {"thread_id": thread_id}}
        )
        checkpoint_tools = [
            m for m in snapshot.values["messages"] if isinstance(m, ToolMessage)
        ]
        assert checkpoint_tools
        for tool_message in checkpoint_tools:
            assert "LOT-992" not in str(tool_message.content)
            assert "紫外老化" not in str(tool_message.content)

        evidence_section = prompt_text.split("## 证据摘录", 1)[1].split("\n## ", 1)[0]
        evidence_refs = re.findall(
            r"raw_record_id=([0-9a-f-]{36}),\s*sequence=(\d+)", evidence_section
        )
        assert evidence_refs
        archived = await archive.list_records(session_id)
        by_id = {record.id: record for record in archived}
        tool_ref_records = []
        non_tool_ref_records = []
        for raw_id, sequence in evidence_refs:
            record = by_id.get(UUID(raw_id))
            assert record is not None
            assert record.sequence == int(sequence)
            if record.kind == "tool.result":
                tool_ref_records.append(record)
            else:
                non_tool_ref_records.append(record)
        assert tool_ref_records, "expected evidence cited from tool.result records"
        assert non_tool_ref_records, "expected evidence cited from message records"
        assert any(
            "LOT-992" in r.payload_text or "13.7%" in r.payload_text
            for r in tool_ref_records
        )

        active = await repo.get_active(thread_id)
        assert active is not None
        assert "ev-temp-new" in active.covered_message_ids
        assert "ev-ai-msg" in active.covered_message_ids
        covered_tool_msg_ids = {
            m.id
            for m in snapshot.values["messages"]
            if isinstance(m, ToolMessage) and m.id is not None
        }
        assert covered_tool_msg_ids & set(active.covered_message_ids)
        slots = await repo.slots_for(active.projection_id)
        assert any(s.slot_key == "evidence" for s in slots)

    async def test_hash_and_latest_slot_win_are_deterministic_under_reorder(self) -> None:
        budget = ContextBudget(max_tokens=12000)
        builder = ProjectionBuilder(budget)
        session_id = uuid4()
        scope = CompactionScope(
            session_id=session_id,
            thread_id="thread-det",
            actor_kind="main_assistant",
            actor_id="main",
        )
        actor = ArchiveActor(
            tenant_id=str(uuid4()),
            user_id=str(uuid4()),
            session_id=str(session_id),
            run_id="run-det",
        )
        old_rec = ArchiveRecord(
            id=uuid4(),
            sequence=4,
            actor=actor,
            kind="user.input",
            payload={"message": {"content": "固化压力不得超过 3 MPa。"}},
            payload_text="",
            sha256="a" * 64,
            integrity="complete",
            source="raw_runtime",
            created_at=datetime.now(UTC),
        )
        new_rec = replace(old_rec, id=uuid4(), sequence=19)
        new_rec = replace(
            new_rec,
            payload={"message": {"content": "固化压力上限调整为 7 MPa。"}},
        )
        other_rec = replace(old_rec, id=uuid4(), sequence=12)
        other_rec = replace(
            other_rec,
            payload={"message": {"content": "包装规格必须采用真空袋。"}},
        )
        msg_old = HumanMessage(content="固化压力不得超过 3 MPa。", id="m-old")
        msg_other = HumanMessage(content="包装规格必须采用真空袋。", id="m-other")
        msg_new = HumanMessage(content="固化压力上限调整为 7 MPa。", id="m-new")

        opening_msg = HumanMessage(content="初始研发任务：固化工艺探索", id="m-open")
        base_data = ProjectionBuildInput(
            scope=scope,
            opening_message=opening_msg,
            opening_record_id=old_rec.id,
            opening_sequence=old_rec.sequence,
            covered_messages=(msg_old, msg_other, msg_new),
            tail_message_ids=("m-tail",),
            tail_start_message_id="m-tail",
            tail_start_sequence=30,
            last_covered_message_id="m-new",
            from_seq=4,
            to_seq=19,
            replaced_record_ids=(old_rec.id, other_rec.id, new_rec.id),
            seq_by_record={old_rec.id: 4, other_rec.id: 12, new_rec.id: 19},
            archive_records=(new_rec, old_rec, other_rec),
            position_record_ids={0: old_rec.id, 1: other_rec.id, 2: new_rec.id},
        )
        first_p, first_s = builder.build(base_data)
        second_p, second_s = builder.build(
            replace(base_data, archive_records=(other_rec, new_rec, old_rec))
        )
        assert first_p.content_hash == second_p.content_hash
        assert first_p.projection_id == second_p.projection_id
        assert first_p.content_text == second_p.content_text
        assert first_s == second_s
        assert "7 MPa" in first_p.content_text
        assert "3 MPa" not in first_p.content_text


class TestSkeletonIsolationAndLifecycle:
    async def test_tool_skeleton_stays_in_audit_metadata_only(self) -> None:
        tool_name = "skeleton_probe_lookup_xyz"
        catalog = ToolCatalog(
            [
                ToolDefinition(
                    name=tool_name,
                    description="probe tool",
                    args_schema={
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                        "required": ["query"],
                        "additionalProperties": False,
                    },
                    mcp_server="compound",
                )
            ]
        )
        harness = ProjectionRunHarness(
            max_tokens=5000,
            tool_output_max_chars=12000,
            catalog=catalog,
            tools={},
            turns=[],
        )
        session_id = uuid4()
        thread_id = str(session_id)
        history: list[BaseMessage] = [
            HumanMessage(content="初始任务：探索耐压测试。", id="sk-open"),
            HumanMessage(
                content="实验压力不得超过 8 MPa。", id="sk-pressure"
            ),
            AIMessage(
                content="",
                id="sk-ai-covered",
                tool_calls=[
                    {
                        "name": tool_name,
                        "args": {"query": "skeleton-arg-needle-7788"},
                        "id": "call-skel-needle-01",
                    }
                ],
            ),
            ToolMessage(
                content='{"note": "plain output without markers", "reading": 12.5}',
                tool_call_id="call-skel-needle-01",
                name=tool_name,
                id="sk-tool-covered",
            ),
        ]
        for index in range(14):
            history.append(
                HumanMessage(
                    content=f"背景材料段落{index}：" + "常规记录说明" * 45,
                    id=f"sk-fill-{index}",
                )
            )
        history.append(
            HumanMessage(content="最新整理要求请保持。", id="sk-latest")
        )
        state = harness.state(session_id, history)
        state["allowed_tools"] = [tool_name]

        await harness.compiled.ainvoke(
            state, config={"configurable": {"thread_id": thread_id}}
        )

        active = await harness.repo.get_active(thread_id)
        assert active is not None
        assert "skeleton_probe_lookup_xyz" not in active.content_text
        assert "skeleton-arg-needle-7788" not in active.content_text
        assert "call-skel-needle-01" not in active.content_text
        assert "tool_call_id" not in active.content_text

        skeleton_meta = active.audit_metadata["tool_skeleton"]
        assert any(
            item["name"] == tool_name
            and item["tool_call_id"] == "call-skel-needle-01"
            for item in skeleton_meta
        )
        assert active.audit_metadata["tool_call_count"] >= 1

        slots = await harness.repo.slots_for(active.projection_id)
        assert slots
        for slot in slots:
            assert "skeleton" not in slot.slot_key
            assert tool_name not in slot.body
            assert "call-skel-needle-01" not in slot.body
        sent = harness.model.seen[-1]
        sent_text = "\n".join(str(m.content) for m in sent)
        assert "skeleton_probe_lookup_xyz" not in sent_text

    async def test_second_compaction_preserves_earlier_ledger_and_evidence(self) -> None:
        harness = ProjectionRunHarness(max_tokens=5000)
        session_id = uuid4()
        thread_id = str(session_id)
        history: list[BaseMessage] = [
            HumanMessage(content="初始研发背景说明。", id="m2-open"),
            HumanMessage(
                content="干燥时间不得低于 2 小时。", id="m2-dry-old"
            ),
            HumanMessage(
                content="干燥时长下限调整为 5 小时。", id="m2-dry-new"
            ),
            AIMessage(
                content="阶段小结：预烘样品的水分残留实测为 0.42%。",
                id="m2-ai-ev",
            ),
        ]
        for index in range(14):
            history.append(
                HumanMessage(
                    content=f"早期补充段落 {index}：" + "常规内容填充" * 40,
                    id=f"m2-old-{index}",
                )
            )
        history.append(
            HumanMessage(content="第一轮阶段问题", id="m2-latest")
        )

        await harness.compiled.ainvoke(
            harness.state(session_id, history),
            config={"configurable": {"thread_id": thread_id}},
        )
        first = await harness.repo.get_active(thread_id)
        assert first is not None
        assert "5 小时" in first.content_text

        big_new = "新增长背景轮次：" + "新的讨论内容扩展" * 350
        await harness.compiled.ainvoke(
            {"messages": [HumanMessage(content=big_new, id="m2-wave-1")]},
            config={"configurable": {"thread_id": thread_id}},
        )
        await harness.compiled.ainvoke(
            {
                "messages": [
                    HumanMessage(
                        content="再一轮增长背景：" + "持续扩展背景信息" * 350,
                        id="m2-wave-2",
                    )
                ]
            },
            config={"configurable": {"thread_id": thread_id}},
        )

        active = await harness.repo.get_active(thread_id)
        assert active is not None
        assert active.to_seq > first.to_seq
        assert active.projection_id != first.projection_id
        assert "5 小时" in active.content_text
        assert "0.42%" in active.content_text
        assert "2 小时" not in active.content_text
        assert f"from_seq={active.from_seq}" in active.content_text
        assert f"to_seq={active.to_seq}" in active.content_text

    async def test_main_projection_excludes_teammate_ledger_and_evidence(
        self,
    ) -> None:
        harness = ProjectionRunHarness(max_tokens=5000)
        session_id = uuid4()
        main_thread = str(session_id)
        teammate_thread = f"teammate:{uuid4()}"
        teammate_id = "teammate:alpha"

        shared_main: list[BaseMessage] = [
            HumanMessage(content="主任务起始说明。", id="tm-main-open"),
            HumanMessage(
                content="主会话溶剂必须只用乙醇。", id="tm-main-const"
            ),
        ]
        for index in range(14):
            shared_main.append(
                HumanMessage(
                    content=f"主会话背景段落 {index}：" + "主会话普通记录" * 40,
                    id=f"tm-main-fill-{index}",
                )
            )
        shared_main.append(
            HumanMessage(content="主会话收尾问题", id="tm-main-last")
        )

        tm_state = harness.state(session_id, [])
        tm_state.update(
            {
                "actor_kind": "teammate",
                "actor_id": teammate_id,
                "thread_id": teammate_thread,
            }
        )
        tm_history: list[BaseMessage] = [
            HumanMessage(
                content="协作者内部分析任务。", id="tm-co-open"
            ),
            HumanMessage(
                content="协作者内部规则：转速不得超过 900 rpm。",
                id="tm-co-const",
            ),
            AIMessage(
                content="协作者内部实测数据：扭矩读数为 7.7 N·m。",
                id="tm-co-ev",
            ),
        ]
        for index in range(14):
            tm_history.append(
                HumanMessage(
                    content=f"协作者背景 {index}：" + "协作者普通记录" * 40,
                    id=f"tm-co-fill-{index}",
                )
            )
        tm_history.append(
            HumanMessage(content="协作者收尾问题", id="tm-co-last")
        )
        tm_input = {**tm_state, "messages": tm_history}

        main_result, tm_result = await asyncio.gather(
            harness.compiled.ainvoke(
                harness.state(session_id, shared_main),
                config={"configurable": {"thread_id": main_thread}},
            ),
            harness.compiled.ainvoke(
                tm_input,
                config={"configurable": {"thread_id": teammate_thread}},
            ),
        )
        assert main_result and tm_result

        main_active = await harness.repo.get_active(main_thread)
        assert main_active is not None
        assert "乙醇" in main_active.content_text
        assert "900 rpm" not in main_active.content_text
        assert "7.7" not in main_active.content_text


class TestLedgerOriginBoundaries:
    async def test_goal_and_decision_slots_respect_origin_boundaries(self) -> None:
        budget = ContextBudget(max_tokens=12000)
        builder = ProjectionBuilder(budget)
        session_id = uuid4()
        actor = ArchiveActor(
            tenant_id=str(uuid4()),
            user_id=str(uuid4()),
            session_id=str(session_id),
            run_id="run-origin",
        )

        def rec(seq: int, kind: str, payload: Any) -> ArchiveRecord:
            return ArchiveRecord(
                id=uuid4(),
                sequence=seq,
                actor=actor,
                kind=kind,
                payload=payload,
                payload_text=json.dumps(payload, ensure_ascii=False),
                sha256="b" * 64,
                integrity="complete",
                source="raw_runtime",
                created_at=datetime.now(UTC),
            )

        opening_rec = rec(1, "user.input", {"content": "开始项目"})
        goal_rec = rec(3, "user.input", {"content": "研发目标：完成粘结强度验证。"})
        tool_goal_rec = rec(
            5,
            "tool.result",
            {
                "tool_call_id": "c-goal",
                "output": {
                    "goal": "工具返回中的目标字段不应抢占研发目标槽位",
                    "note": "普通背景说明",
                },
            },
        )
        confirm_rec = rec(8, "user.input", {"content": "确认：采用方案 C。"})
        msgs = (
            HumanMessage(content="开始项目", id="o-1"),
            HumanMessage(content="研发目标：完成粘结强度验证。", id="o-goal"),
            AIMessage(
                content="",
                tool_calls=[{"name": "t", "args": {}, "id": "c-goal"}],
                id="o-ai",
            ),
            ToolMessage(
                content="{}",
                tool_call_id="c-goal",
                id="o-t",
            ),
            HumanMessage(content="确认：采用方案 C。", id="o-conf"),
        )
        data = ProjectionBuildInput(
            scope=CompactionScope(
                session_id=session_id,
                thread_id="thread-origin",
                actor_kind="main_assistant",
                actor_id="main",
            ),
            opening_message=msgs[0],
            opening_record_id=opening_rec.id,
            opening_sequence=1,
            covered_messages=msgs,
            tail_message_ids=("t-last",),
            tail_start_message_id="t-last",
            tail_start_sequence=20,
            last_covered_message_id="o-conf",
            from_seq=1,
            to_seq=8,
            replaced_record_ids=tuple(
                r.id for r in (opening_rec, goal_rec, tool_goal_rec, confirm_rec)
            ),
            seq_by_record={},
            archive_records=(confirm_rec, tool_goal_rec, opening_rec, goal_rec),
            position_record_ids={
                0: opening_rec.id,
                1: goal_rec.id,
                3: tool_goal_rec.id,
                4: confirm_rec.id,
            },
        )
        projection, _ = builder.build(data)
        text = projection.content_text
        assert "完成粘结强度验证" in text
        assert "不应抢占研发目标槽位" not in text
        assert "采用方案 C" in text
        assert "已确认结论" in text
