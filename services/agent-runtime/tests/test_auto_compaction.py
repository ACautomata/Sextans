from __future__ import annotations

import json
from typing import Any
from uuid import UUID, uuid4

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langgraph.checkpoint.memory import InMemorySaver
from runtime.app.archive import InMemoryArchiveRecorder
from runtime.app.archive.capture import ArchiveCapture
from runtime.app.collaboration import TeammateRunCoordinator
from runtime.app.compaction.model import CompactionConfig
from runtime.app.compaction.registry import AlgorithmRegistry
from runtime.app.compaction.repository import (
    InMemoryProjectionRepository,
    RecorderArchiveSequenceLookup,
    TrajectoryContentReader,
)
from runtime.app.compaction.use_case import ContextCompactor
from runtime.app.context import ContextBudget
from runtime.app.context_assembly import PromptAssembler
from runtime.app.events import NullEventWriter
from runtime.app.gate.idempotency import InMemoryIdempotencyStore
from runtime.app.graph import ReActGraph
from runtime.app.hotnote.model import HotNoteSnapshot
from runtime.app.operations import InMemoryOperationStore
from runtime.app.review.policy import ReviewPolicy
from runtime.app.review.rules import DeterministicReviewRules
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.activation import SkillActivationCommands
from runtime.app.skills.catalog import ToolCatalog, ToolDefinition
from runtime.app.skills.prompt import AgentPromptBuilder
from runtime.app.skills.registry import SkillRegistry
from sextans.contracts import (
    InterruptAction,
    InterruptResponse,
    OperationWakeup,
    ReviewMode,
    RuntimeMessage,
    RuntimeResumeRequest,
    RuntimeRunRequest,
    TeammateBudget,
    TeammateRunRequest,
)
from sextans.contracts.memory import HotNoteContent
from testsupport.compaction_fakes import ScriptedCompactionModel


class CompactionHarness:
    def __init__(
        self,
        *,
        max_tokens: int = 3000,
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
        self.model = ScriptedCompactionModel(turns=list(turns or []))
        graph = ReActGraph(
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
        )
        self.compiled = graph.compile()
        self.orchestrator = RunOrchestrator(
            self.compiled, NullEventWriter(), archive=self.archive
        )

    @staticmethod
    def base_state(session_id: UUID, messages: list[BaseMessage]) -> dict[str, Any]:
        return {
            "messages": messages,
            "session_id": str(session_id),
            "tenant_id": str(uuid4()),
            "user_id": str(uuid4()),
            "run_id": "run-compact-test",
            "request_id": "req-compact-test",
            "actor_kind": "main_assistant",
            "actor_id": "main",
            "active_skills": [],
            "available_skills": [],
        }


    @staticmethod
    def build_history(
        prefix_chars: int, filler_count: int, filler_chars: int
    ) -> list[BaseMessage]:
        messages: list[BaseMessage] = [
            HumanMessage(
                content="初始任务约束：只能使用水系溶剂，实验温度不得超过 60 度。"
                + "开" * prefix_chars,
                id="msg-opening",
            )
        ]
        for index in range(filler_count):
            messages.append(
                HumanMessage(
                    content=f"第{index}轮补充：历史讨论细节" + f"资{index}" * filler_chars,
                    id=f"msg-old-{index}",
                )
            )
            messages.append(
                AIMessage(
                    content=f"第{index}轮回答：旧结论摘要" + "答" * (filler_chars // 2),
                    id=f"ai-old-{index}",
                )
            )
        messages.append(HumanMessage(content="最新问题：当前浓度是多少？", id="msg-latest"))
        return messages


class TestAutoCompactionMainPath:
    async def test_below_070_does_not_compact_and_keeps_raw_history(self) -> None:
        harness = CompactionHarness(max_tokens=20000)
        history = harness.build_history(50, 4, 80)
        session_id = uuid4()
        state = harness.base_state(session_id, history)

        result = await harness.compiled.ainvoke(
            state, config={"configurable": {"thread_id": str(session_id)}}
        )

        records = await harness.archive.list_records(session_id)
        assert not [r for r in records if r.kind == "context.compacted"]
        assert await harness.repo.get_active(str(session_id)) is None
        sent = harness.model.seen[0]
        for message in history:
            assert any(sent_item.content == message.content for sent_item in sent)
        assert result["messages"][-1].content == "已收到"

    async def test_over_070_compacts_before_call_keeps_head_and_tail_and_checkpoint(
        self,
    ) -> None:
        harness = CompactionHarness(max_tokens=4000, tool_output_max_chars=12000)
        history = harness.build_history(20, 12, 120)
        session_id = uuid4()
        thread_id = str(session_id)
        state = harness.base_state(session_id, history)

        await harness.compiled.ainvoke(
            state, config={"configurable": {"thread_id": thread_id}}
        )

        sent = harness.model.seen[0]
        assert sent[0].type == "system"
        projection_messages = [
            m for m in sent if m.additional_kwargs.get("derived_context") is True
        ]
        assert len(projection_messages) == 1
        projection_message = projection_messages[0]
        assert projection_messages[0] in sent[1:]
        tail_sent = sent[sent.index(projection_message) + 1 :]
        assert tail_sent[-1].content == "最新问题：当前浓度是多少？"
        assert tail_sent[-1].id == "msg-latest"
        tail_tokens = sum(harness.budget.estimate_message(m) for m in tail_sent)
        assert 0 < tail_tokens <= 0.20 * harness.budget.input_budget_tokens
        for message in tail_sent:
            assert any(m.id == message.id and m.content == message.content for m in history)

        projection_text = str(projection_message.content)
        assert "初始任务约束：只能使用水系溶剂，实验温度不得超过 60 度。" in projection_text
        assert "派生上下文" in projection_text
        assert "回查" in projection_text
        assert "msg-old-0" not in {m.id for m in tail_sent}
        sent_text = "\n".join(str(m.content) for m in tail_sent)
        old_non_tail = [
            m
            for m in history
            if m.id != "msg-latest"
            and all(sent_m.id != m.id for sent_m in tail_sent)
        ]
        assert old_non_tail, "expected some older history to be replaced by projection"
        for old in old_non_tail:
            assert str(old.content) not in sent_text

        active = await harness.repo.get_active(thread_id)
        assert active is not None
        assert active.algorithm_version
        assert len(active.content_hash) == 64
        assert active.from_seq >= 1 and active.from_seq <= active.to_seq
        assert active.tail_start_message_id == tail_sent[0].id
        assert active.covered_message_ids == tuple(
            m.id for m in history if m.id not in {sent_m.id for sent_m in tail_sent}
        )

        records = await harness.archive.list_records(session_id)
        compacted = [r for r in records if r.kind == "context.compacted"]
        assert len(compacted) == 1
        event = compacted[0]
        assert event.actor.kind == "main_assistant"
        assert event.actor.id == "main"
        assert event.payload["projection_id"] == str(active.projection_id)
        assert event.payload["from_seq"] == active.from_seq
        assert event.payload["to_seq"] == active.to_seq
        assert event.payload["content_hash"] == active.content_hash
        assert event.payload["algorithm_version"] == active.algorithm_version
        assert event.payload["trigger_source"] == "auto"
        replaced_ids = {UUID(item) for item in event.payload["replaced_record_ids"]}
        assert replaced_ids
        archived_ids = {r.id for r in records}
        assert replaced_ids <= archived_ids
        assert set(event.references) == replaced_ids
        for rid in replaced_ids:
            target = next(r for r in records if r.id == rid)
            assert active.from_seq <= target.sequence <= active.to_seq

        snapshot = await harness.compiled.aget_state(
            {"configurable": {"thread_id": thread_id}}
        )
        checkpoint_messages = snapshot.values["messages"]
        assert [m.content for m in checkpoint_messages[:-1]] == [
            m.content for m in history
        ]
        assert checkpoint_messages[-1].content == "已收到"
        assert len(checkpoint_messages) == len(history) + 1

        assert not [r for r in records if r.kind == "context.trimmed"]
        requests = [r for r in records if r.kind == "model.request"]
        assert len(requests) == 1
        assert requests[0].payload["prompt_trimmed"] is False
        archived_model_messages = requests[0].payload["messages"]
        assert [m["content"] for m in archived_model_messages] == [
            str(m.content) for m in sent
        ]
        responses = [
            r
            for r in records
            if r.kind == "model.response" and r.payload.get("message_id")
        ]
        assert len(responses) == 1
        assert len(harness.model.seen) == 1

    async def test_repeated_turns_reuse_projection_below_trigger_and_advance_watermark(
        self,
    ) -> None:
        harness = CompactionHarness(max_tokens=4000, tool_output_max_chars=12000)
        session_id = uuid4()
        thread_id = str(session_id)
        initial = harness.build_history(20, 12, 120)
        await harness.compiled.ainvoke(
            harness.base_state(session_id, initial),
            config={"configurable": {"thread_id": thread_id}},
        )
        active_first = await harness.repo.get_active(thread_id)
        assert active_first is not None
        compacted_first = [
            r
            for r in await harness.archive.list_records(session_id)
            if r.kind == "context.compacted"
        ]
        assert len(compacted_first) == 1

        snapshot = await harness.compiled.aget_state(
            {"configurable": {"thread_id": thread_id}}
        )
        assert snapshot.values["messages"]
        harness.model.seen.clear()
        await harness.compiled.ainvoke(
            {
                "messages": [HumanMessage(content="短追问", id="msg-follow-1")],
            },
            config={"configurable": {"thread_id": thread_id}},
        )
        active_second = await harness.repo.get_active(thread_id)
        assert active_second is not None
        assert active_second.projection_id == active_first.projection_id
        sent_second = harness.model.seen[0]
        derived = [m for m in sent_second if m.additional_kwargs.get("derived_context")]
        assert len(derived) == 1
        assert derived[0].content == active_first.to_message().content
        assert any(m.content == "短追问" for m in sent_second)
        covered_ids = set(active_first.covered_message_ids)
        assert covered_ids
        assert not any(m.id in covered_ids for m in sent_second)
        records_second = await harness.archive.list_records(session_id)
        assert len([r for r in records_second if r.kind == "context.compacted"]) == 1

        big_new = "新增长讨论" + "测" * 2600
        await harness.compiled.ainvoke(
            {"messages": [HumanMessage(content=big_new, id="msg-big-next")]},
            config={"configurable": {"thread_id": thread_id}},
        )
        active_third = await harness.repo.get_active(thread_id)
        assert active_third is not None
        assert active_third.projection_id != active_first.projection_id
        assert active_third.to_seq > active_first.to_seq
        assert "初始任务约束：只能使用水系溶剂" in active_third.head_opening
        compacted_third = [
            r
            for r in await harness.archive.list_records(session_id)
            if r.kind == "context.compacted"
        ]
        assert len(compacted_third) == 2


class LargeSearchTool:
    def __init__(self, marker: str, *, data_repeat: int = 5000) -> None:
        self._marker = marker
        self._data_repeat = data_repeat
        self.calls: list[dict[str, Any]] = []

    async def invoke(self, args: dict[str, Any], context: Any) -> dict[str, Any]:
        self.calls.append(dict(args))
        return {"ok": True, "marker": self._marker, "data": self._marker * self._data_repeat}


class TestCompactionToolBoundaries:
    def make_search_catalog(self) -> ToolCatalog:
        return ToolCatalog(
            [
                ToolDefinition(
                    name="search_compounds",
                    description="search compounds",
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

    @staticmethod
    def assert_prompt_pairs_complete(messages: list[BaseMessage]) -> None:
        for index, message in enumerate(messages):
            if isinstance(message, ToolMessage):
                preceding_ai = next(
                    (
                        m
                        for m in reversed(messages[:index])
                        if not isinstance(m, ToolMessage)
                    ),
                    None,
                )
                assert isinstance(preceding_ai, AIMessage)
                assert message.tool_call_id in {
                    call["id"] for call in (preceding_ai.tool_calls or [])
                }
            if isinstance(message, AIMessage) and message.tool_calls:
                following_tools = {
                    m.tool_call_id
                    for m in messages[index + 1 :]
                    if isinstance(m, ToolMessage)
                }
                call_ids = {call["id"] for call in message.tool_calls}
                assert call_ids <= following_tools

    async def test_tool_loop_after_tool_result_compacts_without_splitting_pairs(
        self,
    ) -> None:
        # ADR-0016 exempts MCP results from hidden prompt truncation, so keep the
        # complete MCP result small enough to fit whole inside the tail budget.
        marker = "埋点参数X=0.85，温度上限45度。"
        tool = LargeSearchTool(marker, data_repeat=8)
        catalog = self.make_search_catalog()
        turns = [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "search_compounds",
                        "args": {"query": "添加剂"},
                        "id": "call-loop-1",
                    }
                ],
            ),
            AIMessage(content="工具循环最终结论"),
        ]
        harness = CompactionHarness(
            max_tokens=6000,
            tool_output_max_chars=4000,
            turns=turns,
            catalog=catalog,
            tools={"search_compounds": tool},
        )
        session_id = uuid4()
        thread_id = str(session_id)
        older = harness.build_history(20, 35, 80)
        state = harness.base_state(session_id, older)
        state["allowed_tools"] = ["search_compounds"]
        await harness.compiled.aupdate_state(
            {"configurable": {"thread_id": thread_id}}, state, as_node="__start__"
        )
        orchestrator = harness.orchestrator
        request = RuntimeRunRequest(
            session_id=session_id,
            tenant_id=UUID(state["tenant_id"]),
            user_id=UUID(state["user_id"]),
            session_kind="research_task",
            message=RuntimeMessage(
                id=uuid4(), seq=1, content=[{"type": "text", "text": "查询添加剂实测参数"}]
            ),
            request_id="req-tool-loop-compact",
            role="member",
            allowed_tools=["search_compounds"],
            actor_kind="main_assistant",
            actor_id="main",
        )
        await orchestrator.run(request, "run-tool-loop-compact")

        assert len(harness.model.seen) == 2
        assert len(tool.calls) == 1
        second_prompt = harness.model.seen[1]
        self.assert_prompt_pairs_complete(second_prompt)
        derived = [m for m in second_prompt if m.additional_kwargs.get("derived_context")]
        assert len(derived) == 1
        assert "初始任务约束" in str(derived[0].content)

        checkpoint = await harness.compiled.aget_state(
            {"configurable": {"thread_id": thread_id}}
        )
        checkpoint_tool_msgs = [
            m for m in checkpoint.values["messages"] if isinstance(m, ToolMessage)
        ]
        assert len(checkpoint_tool_msgs) == 1
        assert "埋点参数X=0.85" in str(checkpoint_tool_msgs[0].content)
        prompt_tool_msgs = [m for m in second_prompt if isinstance(m, ToolMessage)]
        assert len(prompt_tool_msgs) == 1
        assert prompt_tool_msgs[0].content == checkpoint_tool_msgs[0].content

        records = await harness.archive.list_records(session_id)
        compacted = [r for r in records if r.kind == "context.compacted"]
        assert len(compacted) == 1
        assert compacted[0].payload["trigger_source"] == "auto"
        tool_results = [r for r in records if r.kind == "tool.result"]
        assert tool_results, "tool result raw archive must remain complete"

    async def test_tail_does_not_cut_into_pending_waits_even_over_tail_budget(
        self,
    ) -> None:
        budget = ContextBudget(max_tokens=4000, tool_output_max_chars=12000)
        archive = InMemoryArchiveRecorder()
        capture = ArchiveCapture(archive)
        repo = InMemoryProjectionRepository()
        compactor = ContextCompactor(
            config=CompactionConfig(trigger_fraction=0.70, tail_fraction=0.20),
            repository=repo,
            sequence_lookup=RecorderArchiveSequenceLookup(archive),
            trajectory=capture,
            context_budget=budget,
                        content_reader=TrajectoryContentReader(capture),
                        algorithm_registry=AlgorithmRegistry.default(budget),
        )
        skills = SkillRegistry.default()
        assembler = PromptAssembler(
            ToolCatalog([]),
            SkillActivationCommands(skills),
            AgentPromptBuilder(skills),
            budget,
            capture,
            compaction=compactor,
        )
        messages: list[BaseMessage] = [
            HumanMessage(content="初始约束：水系体系", id="p-open"),
            *[
                HumanMessage(content=f"旧轮{index}：" + "历" * 400, id=f"p-h-{index}")
                for index in range(10)
            ],
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "compute_properties",
                        "args": {"smiles": "CCO", "note": "参" * 700},
                        "id": "call-pending-op",
                    }
                ],
                id="p-ai-pending",
            ),
        ]
        session_id = uuid4()
        state = {
            "session_id": str(session_id),
            "tenant_id": str(uuid4()),
            "user_id": str(uuid4()),
            "run_id": "run-pending",
            "request_id": "req-pending",
            "actor_kind": "main_assistant",
            "actor_id": "main",
            "messages": messages,
            "pending_waits": [
                {
                    "operation_id": "op-1",
                    "tool_call_id": "call-pending-op",
                    "tool_name": "compute_properties",
                }
            ],
        }

        assembly = await assembler.assemble(state, [])
        sent_ids = [m.id for m in assembly.messages]
        assert "p-ai-pending" in sent_ids
        pending_index = sent_ids.index("p-ai-pending")
        pending_message = assembly.messages[pending_index]
        assert isinstance(pending_message, AIMessage)
        assert pending_message.tool_calls[0]["id"] == "call-pending-op"
        derived = [
            m for m in assembly.messages if m.additional_kwargs.get("derived_context")
        ]
        assert len(derived) == 1
        active = await repo.get_active(str(session_id))
        assert active is not None
        assert "p-ai-pending" not in active.covered_message_ids
        assert "p-h-0" in active.covered_message_ids

    async def test_pending_gate_block_is_not_covered_by_projection(self) -> None:
        budget = ContextBudget(max_tokens=4000, tool_output_max_chars=12000)
        archive = InMemoryArchiveRecorder()
        capture = ArchiveCapture(archive)
        repo = InMemoryProjectionRepository()
        compactor = ContextCompactor(
            config=CompactionConfig(trigger_fraction=0.70, tail_fraction=0.20),
            repository=repo,
            sequence_lookup=RecorderArchiveSequenceLookup(archive),
            trajectory=capture,
            context_budget=budget,
                        content_reader=TrajectoryContentReader(capture),
                        algorithm_registry=AlgorithmRegistry.default(budget),
        )
        skills = SkillRegistry.default()
        assembler = PromptAssembler(
            ToolCatalog([]),
            SkillActivationCommands(skills),
            AgentPromptBuilder(skills),
            budget,
            capture,
            compaction=compactor,
        )
        messages: list[BaseMessage] = [
            HumanMessage(content="初始约束：水系体系", id="g-open"),
            *[
                HumanMessage(content=f"旧讨论{index}：" + "材" * 420, id=f"g-h-{index}")
                for index in range(12)
            ],
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "search_compounds",
                        "args": {"query": "待确认查询"},
                        "id": "call-gated",
                    }
                ],
                id="g-ai-gated",
            ),
        ]
        session_id = uuid4()
        state = {
            "session_id": str(session_id),
            "tenant_id": str(uuid4()),
            "user_id": str(uuid4()),
            "run_id": "run-gated",
            "request_id": "req-gated",
            "actor_kind": "main_assistant",
            "actor_id": "main",
            "messages": messages,
            "pending_gate": {"interrupt_id": "int-1", "reviews": []},
        }

        assembly = await assembler.assemble(state, [])
        active = await repo.get_active(str(session_id))
        assert active is not None
        assert "g-ai-gated" not in active.covered_message_ids
        assert any(m.id == "g-ai-gated" for m in assembly.messages)


class TestToolTailCutting:
    async def test_tail_cuts_only_between_tool_blocks_with_no_orphan_results(self) -> None:
        budget = ContextBudget(max_tokens=5000, tool_output_max_chars=12000)
        archive = InMemoryArchiveRecorder()
        capture = ArchiveCapture(archive)
        repo = InMemoryProjectionRepository()
        compactor = ContextCompactor(
            config=CompactionConfig(trigger_fraction=0.70, tail_fraction=0.20),
            repository=repo,
            sequence_lookup=RecorderArchiveSequenceLookup(archive),
            trajectory=capture,
            context_budget=budget,
                        content_reader=TrajectoryContentReader(capture),
                        algorithm_registry=AlgorithmRegistry.default(budget),
        )
        skills = SkillRegistry.default()
        assembler = PromptAssembler(
            ToolCatalog([]),
            SkillActivationCommands(skills),
            AgentPromptBuilder(skills),
            budget,
            capture,
            compaction=compactor,
        )
        messages: list[BaseMessage] = [
            HumanMessage(content="初始任务：筛查溶剂兼容性", id="t-open")
        ]
        for index in range(10):
            messages.append(
                AIMessage(
                    content=f"调用工具 {index}",
                    tool_calls=[
                        {
                            "name": "search_compounds",
                            "args": {"query": f"solvent-{index}"},
                            "id": f"call-t-{index}",
                        }
                    ],
                    id=f"t-ai-{index}",
                )
            )
            messages.append(
                ToolMessage(
                    content=json.dumps(
                        {"ok": True, "index": index, "rows": "溶" * 700},
                        ensure_ascii=False,
                    ),
                    tool_call_id=f"call-t-{index}",
                    name="search_compounds",
                    id=f"t-tool-{index}",
                )
            )
        messages.append(HumanMessage(content="汇总当前结果", id="t-latest"))
        session_id = uuid4()
        state = {
            "session_id": str(session_id),
            "tenant_id": str(uuid4()),
            "user_id": str(uuid4()),
            "run_id": "run-tool-tail",
            "request_id": "req-tool-tail",
            "actor_kind": "main_assistant",
            "actor_id": "main",
            "messages": messages,
        }

        assembly = await assembler.assemble(state, [])
        sent = assembly.messages
        TestCompactionToolBoundaries.assert_prompt_pairs_complete(sent)
        derived_idx = next(
            i
            for i, m in enumerate(sent)
            if m.additional_kwargs.get("derived_context") is True
        )
        tail = sent[derived_idx + 1 :]
        tail_tokens = sum(budget.estimate_message(m) for m in tail)
        assert 0 < tail_tokens <= 0.20 * budget.input_budget_tokens
        active = await repo.get_active(str(session_id))
        assert active is not None
        covered_call_ids = {
            call["id"]
            for m in messages
            if isinstance(m, AIMessage) and m.id in active.covered_message_ids
            for call in (m.tool_calls or [])
        }
        tail_tool_ids = {
            m.tool_call_id for m in tail if isinstance(m, ToolMessage)
        }
        assert covered_call_ids.isdisjoint(tail_tool_ids)
        covered_tool_ids = {
            f"call-t-{i}"
            for i in range(10)
            if f"t-tool-{i}" in active.covered_message_ids
        }
        assert tail_tool_ids.isdisjoint(covered_tool_ids)
        assert "t-latest" in {m.id for m in tail}


class TestCompactionIsolationAndLifecycle:
    async def test_main_and_teammate_share_mechanism_but_isolate_by_thread_id(self) -> None:
        task_id = uuid4()
        tenant_id = uuid4()
        user_id = uuid4()
        teammate_id = uuid4()
        archive = InMemoryArchiveRecorder()
        repo = InMemoryProjectionRepository()
        model = ScriptedCompactionModel()
        skills = SkillRegistry.default()
        full_catalog = ToolCatalog.default()
        catalog = ToolCatalog([full_catalog.get("search_compounds")])
        policy = ReviewPolicy(DeterministicReviewRules.default(skills, catalog))
        budget = ContextBudget(max_tokens=6000, tool_output_max_chars=12000)
        graph = ReActGraph(
            model,
            tools={"search_compounds": lambda args: {"ok": True}},
            catalog=catalog,
            skills=skills,
            policy=policy,
            checkpointer=InMemorySaver(),
            context_budget=budget,
            archive=archive,
            compaction_config=CompactionConfig(
                trigger_fraction=0.70, tail_fraction=0.20
            ),
            projection_repository=repo,
        ).compile()
        orchestrator = RunOrchestrator(
            graph, NullEventWriter(), archive=archive, skills=skills
        )
        teammate_coordinator = TeammateRunCoordinator(orchestrator)

        for turn in (1, 2, 3):
            main_text = f"主助手专属头约束-{turn}：" + ("主" * (1700 if turn == 1 else 900))
            await orchestrator.run(
                RuntimeRunRequest(
                    session_id=task_id,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    session_kind="research_task",
                    message=RuntimeMessage(
                        id=uuid4(),
                        seq=turn,
                        content=[{"type": "text", "text": main_text}],
                    ),
                    request_id=f"req-main-{turn}",
                    role="member",
                    active_skills=["molecule_screening"],
                    actor_kind="main_assistant",
                    actor_id="main",
                ),
                f"run-main-{turn}",
            )
        for turn in (1, 2, 3):
            tm_task = f"协作者专属头约束-{turn}：" + ("协" * (4200 if turn == 1 else 2000))
            await teammate_coordinator.execute(
                TeammateRunRequest(
                    research_task_id=task_id,
                    teammate_id=teammate_id,
                    actor_id=f"teammate:{teammate_id}",
                    tenant_id=tenant_id,
                    user_id=user_id,
                    role="member",
                    name="筛查协作者",
                    task=tm_task,
                    tools=[],
                    context_refs=[],
                    budget=TeammateBudget(max_tool_calls=2, timeout_seconds=30),
                    run_id=f"run-tm-{turn}",
                    request_id=f"req-tm-{turn}",
                    team_task_id=uuid4(),
                )
            )

        main_thread = str(task_id)
        tm_thread = f"teammate:{teammate_id}"
        main_active = await repo.get_active(main_thread)
        tm_active = await repo.get_active(tm_thread)
        assert main_active is not None
        assert tm_active is not None
        assert main_active.projection_id != tm_active.projection_id
        assert main_active.thread_id == main_thread
        assert tm_active.thread_id == tm_thread
        assert main_active.actor_kind == "main_assistant" and main_active.actor_id == "main"
        assert tm_active.actor_kind == "teammate" and tm_active.actor_id == tm_thread
        assert "主助手专属头约束-1" in main_active.head_opening
        assert "协作者专属头约束" not in main_active.head_opening
        assert "协作者专属头约束-1" in tm_active.head_opening
        assert "主助手专属头约束" not in tm_active.head_opening

        records = await archive.list_records(task_id)
        compacted = [r for r in records if r.kind == "context.compacted"]
        main_events = [r for r in compacted if r.actor.kind == "main_assistant"]
        tm_events = [r for r in compacted if r.actor.kind == "teammate"]
        assert main_events and tm_events
        assert all(r.actor.id == "main" for r in main_events)
        assert all(r.actor.id == tm_thread for r in tm_events)

        main_prompts = [
            [str(m.content) for m in seen]
            for seen in model.seen
            if any("主助手专属头约束" in str(m.content) for m in seen)
        ]
        tm_prompts = [
            [str(m.content) for m in seen]
            for seen in model.seen
            if any("协作者专属头约束" in str(m.content) for m in seen)
        ]
        assert main_prompts and tm_prompts
        last_main = "\n".join(main_prompts[-1])
        last_tm = "\n".join(tm_prompts[-1])
        assert "主助手专属头约束-1" in last_main
        assert "协作者专属头约束" not in last_main
        assert "协作者专属头约束-1" in last_tm
        assert "主助手专属头约束" not in last_tm

        main_snapshot = await graph.aget_state(
            {"configurable": {"thread_id": main_thread}}
        )
        tm_snapshot = await graph.aget_state(
            {"configurable": {"thread_id": tm_thread}}
        )
        main_raw = "\n".join(str(m.content) for m in main_snapshot.values["messages"])
        tm_raw = "\n".join(str(m.content) for m in tm_snapshot.values["messages"])
        assert "主助手专属头约束-1" in main_raw
        assert "主助手专属头约束-1" not in tm_raw
        assert "协作者专属头约束-1" in tm_raw
        assert "协作者专属头约束-1" not in main_raw

    async def test_interrupt_resume_on_compacted_session_keeps_context_and_checkpoint(
        self,
    ) -> None:
        skills = SkillRegistry.default()
        catalog = ToolCatalog.default()
        archive = InMemoryArchiveRecorder()
        repo = InMemoryProjectionRepository()
        budget = ContextBudget(max_tokens=16000, tool_output_max_chars=12000)
        policy = ReviewPolicy(DeterministicReviewRules.default(skills, catalog))
        turns = [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "search_compounds",
                        "args": {"query": "成膜添加剂"},
                        "id": "call-ir-1",
                    }
                ],
                id="ir-ai-gated",
            ),
            AIMessage(content="", tool_calls=[{"name": "get_goal", "args": {}, "id": "new"}]),
            AIMessage(content="恢复后的最终结论", id="ir-ai-final"),
        ]
        model = ScriptedCompactionModel(turns=turns)
        events = NullEventWriter()
        graph = ReActGraph(
            model,
            tools={"search_compounds": lambda args: {"ok": True, "items": ["EC"]}},
            catalog=catalog,
            skills=skills,
            policy=policy,
            events=events,
            checkpointer=InMemorySaver(),
            context_budget=budget,
            archive=archive,
            compaction_config=CompactionConfig(
                trigger_fraction=0.70, tail_fraction=0.20
            ),
            projection_repository=repo,
        ).compile()
        orchestrator = RunOrchestrator(
            graph,
            events,
            idempotency=InMemoryIdempotencyStore(),
            skills=skills,
            archive=archive,
        )
        session_id = uuid4()
        thread_id = str(session_id)
        config = {"configurable": {"thread_id": thread_id}}
        long_opening = "初始长任务：" + "约" * 3200
        await graph.aupdate_state(
            config,
            {
                "messages": [
                    HumanMessage(content=long_opening, id="ir-human-0"),
                    AIMessage(content="早期回复", id="ir-ai-pre"),
                ],
                "session_id": str(session_id),
            },
            as_node="__start__",
        )
        request = RuntimeRunRequest(
            session_id=session_id,
            tenant_id=uuid4(),
            user_id=uuid4(),
            session_kind="research_task",
            message=RuntimeMessage(
                id=uuid4(), seq=1, content=[{"type": "text", "text": "继续执行筛查工具"}]
            ),
            goal={"id": str(uuid4()), "revision": 1, "objective": "旧要求", "status": "running"},
            request_id="req-ir-1",
            review_mode=ReviewMode.MANUAL,
            active_skills=["molecule_screening"],
            role="member",
            actor_kind="main_assistant",
            actor_id="main",
        )
        await orchestrator.run(request, "run-ir-1")

        interrupted = await graph.aget_state(config)
        assert interrupted.interrupts
        assert interrupted.values.get("pending_gate")
        before_resume_checkpoint = [
            (m.id, m.content) for m in interrupted.values["messages"]
        ]
        active_at_gate = await repo.get_active(thread_id)
        assert active_at_gate is not None

        resume = RuntimeResumeRequest(
            session_id=session_id,
            tenant_id=request.tenant_id,
            user_id=request.user_id,
            interrupt_id=interrupted.values["pending_gate"]["interrupt_id"],
            idempotency_key="idem-ir-1",
            response=InterruptResponse(action=InterruptAction.CONFIRM),
            request_id="req-ir-resume",
        )
        revised = {**request.goal, "revision": 2, "objective": "只筛选低温添加剂"}
        await orchestrator.execute_resume(resume, "run-ir-resume", goal=revised)
        assert "只筛选低温添加剂" in model.seen[1][2].content
        read_gate = (await graph.aget_state(config)).values["pending_gate"]
        await orchestrator.execute_resume(
            resume.model_copy(update={
                "interrupt_id": read_gate["interrupt_id"], "idempotency_key": "idem-ir-2"
            }), "run-ir-read", goal=revised,
        )
        assert "只筛选低温添加剂" in model.seen[-1][-1].content

        after = await graph.aget_state(config)
        assert not after.interrupts
        after_pairs = [(m.id, m.content) for m in after.values["messages"]]
        for pair in before_resume_checkpoint:
            assert pair in after_pairs
        last_prompt = model.seen[-1]
        TestCompactionToolBoundaries.assert_prompt_pairs_complete(last_prompt)
        derived = [m for m in last_prompt if m.additional_kwargs.get("derived_context")]
        assert len(derived) == 1
        assert "初始长任务" in str(derived[0].content)
        tool_msgs = [m for m in last_prompt if isinstance(m, ToolMessage)]
        assert any(m.tool_call_id == "call-ir-1" for m in tool_msgs)
        records = await archive.list_records(session_id)
        assert not [
            r
            for r in records
            if r.kind == "context.compaction.failed"
        ]
        model_requests = [r for r in records if r.kind == "model.request"]
        assert len(model_requests) == len(model.seen)


class PendingComputeTool:
    async def invoke(self, args: dict[str, Any], context: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "pending": True,
            "operation_id": "op-async-182",
            "correlation_id": "call-async-182",
        }


class TestCompactionPendingWaitsWake:
    async def test_wake_after_pending_waits_keeps_late_pair_outside_projection(self) -> None:
        archive = InMemoryArchiveRecorder()
        repo = InMemoryProjectionRepository()
        budget = ContextBudget(max_tokens=4000, tool_output_max_chars=12000)
        operations = InMemoryOperationStore()
        catalog = ToolCatalog(
            [
                ToolDefinition(
                    name="compute_properties",
                    description="compute",
                    args_schema={"type": "object", "properties": {}},
                    mcp_server="properties",
                )
            ]
        )
        skills = SkillRegistry.default()
        policy = ReviewPolicy(DeterministicReviewRules.default(skills, catalog))
        turns = [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "compute_properties",
                        "args": {"smiles": "CCO"},
                        "id": "call-async-182",
                    }
                ],
                id="ai-async-head",
            ),
            AIMessage(content="异步结果已收到并总结", id="ai-after-wake"),
        ]
        model = ScriptedCompactionModel(turns=turns)
        graph = ReActGraph(
            model,
            tools={"compute_properties": PendingComputeTool()},
            catalog=catalog,
            skills=skills,
            policy=policy,
            checkpointer=InMemorySaver(),
            context_budget=budget,
            operations=operations,
            archive=archive,
            compaction_config=CompactionConfig(
                trigger_fraction=0.70, tail_fraction=0.20
            ),
            projection_repository=repo,
        ).compile()
        orchestrator = RunOrchestrator(
            graph, NullEventWriter(), operations=operations, archive=archive, skills=skills
        )
        session_id = uuid4()
        thread_id = str(session_id)
        config = {"configurable": {"thread_id": thread_id}}
        await graph.aupdate_state(
            config,
            {
                "messages": [
                    HumanMessage(
                        content="初始异步前置约束：水系体系。" + "前" * 3000,
                        id="w-open",
                    ),
                    AIMessage(content="前置分析完成", id="w-ai-0"),
                ]
            },
            as_node="__start__",
        )
        request = RuntimeRunRequest(
            session_id=session_id,
            tenant_id=uuid4(),
            user_id=uuid4(),
            session_kind="research_task",
            message=RuntimeMessage(
                id=uuid4(), seq=1, content=[{"type": "text", "text": "发起异步物性计算"}]
            ),
            request_id="req-w-1",
            active_skills=["molecule_screening"],
            role="member",
            actor_kind="main_assistant",
            actor_id="main",
        )
        await orchestrator.run(request, "run-w-1")

        waiting = await graph.aget_state(config)
        assert [w["operation_id"] for w in waiting.values["pending_waits"]] == [
            "op-async-182"
        ]
        assert len(model.seen) == 1
        async_ai = next(
            m
            for m in waiting.values["messages"]
            if isinstance(m, AIMessage)
            and any(c["id"] == "call-async-182" for c in (m.tool_calls or []))
        )
        async_ai_id = str(async_ai.id)
        first_active = await repo.get_active(thread_id)
        assert first_active is not None
        assert async_ai_id not in first_active.covered_message_ids

        wake_request = request.model_copy(
            update={
                "message": None,
                "wakeups": [
                    OperationWakeup(
                        event_id="evt-wake-182",
                        operation_id="op-async-182",
                        tool_call_id="call-async-182",
                        tool_name="compute_properties",
                        correlation_id="call-async-182",
                        status="completed",
                        output={"ok": True, "conductivity": "12.5 mS/cm"},
                    )
                ],
            }
        )
        await orchestrator.wake(wake_request, "run-wake-1")

        assert len(model.seen) == 2
        woken = await graph.aget_state(config)
        assert not woken.values["pending_waits"]
        final_prompt = model.seen[1]
        TestCompactionToolBoundaries.assert_prompt_pairs_complete(final_prompt)
        sent_ids = [m.id for m in final_prompt]
        assert async_ai_id in sent_ids
        final_active = await repo.get_active(thread_id)
        assert final_active is not None
        assert async_ai_id not in final_active.covered_message_ids
        head_prompt_msg = next(m for m in final_prompt if m.id == async_ai_id)
        head_pos = final_prompt.index(head_prompt_msg)
        matched_tools = [
            m
            for m in final_prompt[head_pos + 1 :]
            if isinstance(m, ToolMessage) and m.tool_call_id == "call-async-182"
        ]
        assert len(matched_tools) == 1
        assert "12.5" in str(matched_tools[0].content)



class CompactionHotNoteReaderStub:
    def __init__(self, snapshot: HotNoteSnapshot) -> None:
        self.snapshot = snapshot
        self.calls: list[tuple[UUID, UUID]] = []

    async def current(self, tenant_id: UUID, session_id: UUID) -> HotNoteSnapshot:
        self.calls.append((tenant_id, session_id))
        return self.snapshot


class TestCompactionWithHotNote:
    async def test_compacted_prompt_keeps_l0_hot_note_in_system_block(self) -> None:
        budget = ContextBudget(max_tokens=3000, tool_output_max_chars=12000)
        archive = InMemoryArchiveRecorder()
        capture = ArchiveCapture(archive)
        compactor = ContextCompactor(
            config=CompactionConfig(trigger_fraction=0.70, tail_fraction=0.20),
            repository=InMemoryProjectionRepository(),
            sequence_lookup=RecorderArchiveSequenceLookup(archive),
            trajectory=capture,
            context_budget=budget,
                        content_reader=TrajectoryContentReader(capture),
                        algorithm_registry=AlgorithmRegistry.default(budget),
        )
        snapshot = HotNoteSnapshot(
            version=4,
            revision_id=uuid4(),
            content=HotNoteContent(
                goal="L0-HOT-NOTE-182-MARK 验证低温电解液配方",
                hotspots=["添加剂 B 比例"],
                hypotheses=[],
                unresolved_questions=[],
                retrieval_manual="",
                source_refs=[],
                sql_templates=[],
            ),
            content_sha256="a" * 64,
        )
        reader = CompactionHotNoteReaderStub(snapshot)
        skills = SkillRegistry.default()
        assembler = PromptAssembler(
            ToolCatalog([]),
            SkillActivationCommands(skills),
            AgentPromptBuilder(skills),
            budget,
            capture,
            hot_note_reader=reader,
            compaction=compactor,
        )
        tenant_id = uuid4()
        session_id = uuid4()
        state = {
            "tenant_id": str(tenant_id),
            "session_id": str(session_id),
            "actor_kind": "main_assistant",
            "actor_id": "main",
            "run_id": "run-hn-1",
            "request_id": "req-hn-1",
            "messages": [
                HumanMessage(content="初始约束：水系体系", id="hn-open"),
                *[
                    HumanMessage(content=f"旧轮{index}：" + "历" * 400, id=f"hn-h-{index}")
                    for index in range(12)
                ],
            ],
        }

        assembly = await assembler.assemble(state, [])

        assert assembly.projection is not None
        assert isinstance(assembly.input_messages[0], SystemMessage)
        system_text = str(assembly.input_messages[0].content)
        assert "<hot_note_l0" in system_text
        assert "L0-HOT-NOTE-182-MARK" in system_text
        assert any("<derived_context" in str(m.content) for m in assembly.messages)
        assert reader.calls == [(tenant_id, session_id)]

        below = await assembler.assemble(
            {**state, "messages": [HumanMessage(content="短问题", id="hn-short")]},
            [],
        )
        assert below.projection is None
        assert "<hot_note_l0" in str(below.input_messages[0].content)


class TestCompactionVerbatimTailConsistency:
    async def test_oversized_single_block_falls_back_without_projection_shrink_or_failure(
        self,
    ) -> None:
        harness = CompactionHarness(
            max_tokens=4000, tool_output_max_chars=12000, trigger_fraction=0.70, tail_fraction=0.20
        )
        session_id = uuid4()
        thread_id = str(session_id)
        big_text = "最新关键参数：" + "铂" * 3000
        history: list[BaseMessage] = [
            HumanMessage(
                content="初始约束：水系体系，温度不超过 50 度。" + "开" * 100, id="vb-open"
            ),
            *[
                msg
                for index in range(10)
                for msg in (
                    HumanMessage(
                        content=f"第{index}轮约束补充 " + "资" * 400, id=f"vb-h-{index}"
                    ),
                    AIMessage(
                        content=f"第{index}轮结论 " + "答" * 200, id=f"vb-a-{index}"
                    ),
                )
            ],
            HumanMessage(content=big_text, id="vb-big-latest"),
        ]
        state = harness.base_state(session_id, history)

        await harness.compiled.ainvoke(
            state, config={"configurable": {"thread_id": thread_id}}
        )

        sent = harness.model.seen[0]
        derived = [m for m in sent if m.additional_kwargs.get("derived_context")]
        assert derived == [], "oversized single tail block must fall back instead of shrinking tail"
        prompt_tokens = sum(harness.budget.estimate_message(m) for m in sent[1:])
        assert 0 < prompt_tokens <= harness.budget.input_budget_tokens
        records = await harness.archive.list_records(session_id)
        assert [r for r in records if r.kind == "context.compacted"] == []
        assert [r for r in records if r.kind == "context.compaction.failed"] == []
        assert [r for r in records if r.kind == "context.trimmed"]
        assert await harness.repo.get_active(thread_id) is None
        circuit = await harness.repo.load_circuit(thread_id)
        assert circuit is None or circuit.consecutive_failures == 0

        snapshot = await harness.compiled.aget_state({"configurable": {"thread_id": thread_id}})
        checkpoint_texts = [str(m.content) for m in snapshot.values["messages"]]
        assert big_text in checkpoint_texts

    async def test_same_watermark_followup_view_keeps_identical_verbatim_tail(self) -> None:
        harness = CompactionHarness(max_tokens=4000, tool_output_max_chars=12000)
        session_id = uuid4()
        thread_id = str(session_id)
        history = harness.build_history(100, 12, 120)

        await harness.compiled.ainvoke(
            harness.base_state(session_id, history),
            config={"configurable": {"thread_id": thread_id}},
        )
        sent_first = harness.model.seen[0]
        idx_first = next(
            i for i, m in enumerate(sent_first) if m.additional_kwargs.get("derived_context")
        )
        tail_first = [(m.id, m.content) for m in sent_first[idx_first + 1 :]]
        assert tail_first

        await harness.compiled.ainvoke(
            {"messages": [HumanMessage(content="短追问", id="vb-follow-short")]},
            config={"configurable": {"thread_id": thread_id}},
        )
        sent_second = harness.model.seen[1]
        idx_second = next(
            i for i, m in enumerate(sent_second) if m.additional_kwargs.get("derived_context")
        )
        tail_second = [(m.id, m.content) for m in sent_second[idx_second + 1 :]]
        assert tail_second[: len(tail_first)] == tail_first
        assert tail_second[-1][0] == "vb-follow-short"
