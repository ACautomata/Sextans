from __future__ import annotations

import json
from uuid import uuid4

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from runtime.app.context import ContextBudget
from runtime.app.graph import ReActGraph
from runtime.app.handoff.draft import HandoffDraftGraph, HandoffDraftRunner
from runtime.app.handoff.draft_context import HandoffDraftContextBuilder
from runtime.app.llm import ScriptedChatModel
from runtime.app.skills.registry import SkillRegistry

DRAFT_JSON = json.dumps(
    {
        "prompt": "基于上游候选分子筛选满足高镍三元电解液要求的配方。",
        "payload": {"candidates": [], "criteria": {}, "evidence_refs": []},
        "artifact_refs": [],
        "suggested_skills": ["formulation_screening"],
        "redaction_notes": [],
    },
    ensure_ascii=False,
)


class DraftReplyRecorder:
    """Scripted chat model responder that records every prompt it receives."""

    def __init__(self) -> None:
        self.seen: list[list[BaseMessage]] = []

    def __call__(self, messages: list[BaseMessage]) -> str:
        self.seen.append(list(messages))
        return DRAFT_JSON


class TestHandoffDraftContextRetention:
    def long_conversation_with_early_constraint(self) -> list[BaseMessage]:
        early = HumanMessage(
            content=(
                "关键约束：必须避免使用含氟添加剂，配方成本控制在每公斤 80 元以内，"
                "项目代号 ZETA-91。"
            )
        )
        later: list[BaseMessage] = []
        for index in range(1, 61):
            line = (
                f"第 {index} 轮讨论：继续评估候选分子 M-{index:03d} 的氧化电位与成膜性能，"
                f"当前倾向保留方案 {index}。"
            )
            if index % 2:
                later.append(HumanMessage(content=line))
            else:
                later.append(AIMessage(content="已记录：" + line * 4))
        return [early, *later]

    def prompt_text(self, messages: list[BaseMessage]) -> str:
        return "\n".join(str(message.content) for message in messages)

    async def test_draft_context_keeps_early_key_constraint_after_long_discussion(self) -> None:
        recorder = DraftReplyRecorder()
        budget = ContextBudget(max_tokens=3000, tool_output_max_chars=400)
        graph = HandoffDraftGraph(
            ScriptedChatModel(responder=recorder),
            context_budget=budget,
        ).compile()
        messages = self.long_conversation_with_early_constraint()

        result = await graph.ainvoke(
            {
                "messages": messages,
                "stage": "molecule",
                "active_skills": ["molecule_screening"],
                "artifacts": [],
                "instruction": "",
            }
        )

        sent = recorder.seen[0]
        text = self.prompt_text(sent)
        assert "ZETA-91" in text
        assert "必须避免使用含氟添加剂" in text
        assert "配方成本控制在每公斤 80 元以内" in text
        sent_tokens = sum(budget.estimate_message(message) for message in sent)
        assert sent_tokens <= budget.max_tokens

        report = result["context_report"]
        assert report["total_messages"] == len(messages)
        assert report["max_tokens"] == budget.max_tokens
        assert report["included_messages"] > 0
        assert (
            report["included_messages"]
            + report["summarized_messages"]
            + report["dropped_messages"]
            == len(messages)
        )
        assert report["summarized_messages"] + report["dropped_messages"] > 0


class TestHandoffDraftContextReport:
    def prompt_text(self, messages: list[BaseMessage]) -> str:
        return "\n".join(str(message.content) for message in messages)

    async def test_lossless_conversation_reports_every_message_included(self) -> None:
        recorder = DraftReplyRecorder()
        budget = ContextBudget(max_tokens=4000, tool_output_max_chars=400)
        graph = HandoffDraftGraph(
            ScriptedChatModel(responder=recorder), context_budget=budget
        ).compile()
        messages = [
            HumanMessage(content="请筛选适合高镍三元电解液的成膜添加剂。"),
            AIMessage(content="已筛出候选分子 M-001。"),
            HumanMessage(content="补充约束：优先考虑成膜性能。"),
        ]

        result = await graph.ainvoke(
            {
                "messages": messages,
                "stage": "molecule",
                "active_skills": ["molecule_screening"],
                "artifacts": [],
                "instruction": "",
            }
        )

        assert result["context_report"] == {
            "total_messages": 3,
            "included_messages": 3,
            "summarized_messages": 0,
            "dropped_messages": 0,
            "truncated_messages": 0,
            "max_tokens": 4000,
        }
        text = self.prompt_text(recorder.seen[0])
        assert "M-001" in text
        assert "补充约束：优先考虑成膜性能" in text

    async def test_middle_conversation_becomes_labelled_incomplete_digest(self) -> None:
        recorder = DraftReplyRecorder()
        budget = ContextBudget(max_tokens=3000, tool_output_max_chars=400)
        graph = HandoffDraftGraph(
            ScriptedChatModel(responder=recorder), context_budget=budget
        ).compile()
        messages: list[BaseMessage] = [
            HumanMessage(content="早期关键约束：避免含氟添加剂 EARLY-1。"),
            *[
                HumanMessage(content=f"第 {index} 轮补充讨论，继续比较候选方案 {index}。")
                for index in range(1, 41)
            ],
            HumanMessage(content="中间约定：必须采用磷酸铁锂路线 MIDDLE-77。"),
            *[
                AIMessage(content=f"第 {index} 轮结论：方案 {index} 仍可继续筛选。" * 6)
                for index in range(1, 41)
            ],
            HumanMessage(content="最后补充：请输出报告 RECENT-88。"),
        ]

        result = await graph.ainvoke(
            {
                "messages": messages,
                "stage": "molecule",
                "active_skills": ["molecule_screening"],
                "artifacts": [],
                "instruction": "",
            }
        )

        sent = recorder.seen[0]
        text = self.prompt_text(sent)
        assert "EARLY-1" in text
        assert "RECENT-88" in text
        digest = next(
            message
            for message in sent
            if "较早对话中压缩出的消息摘录" in str(message.content)
        )
        assert "MIDDLE-77" in str(digest.content)
        assert "不完整" in str(digest.content)
        assert "用户：" in str(digest.content)
        report = result["context_report"]
        assert report["summarized_messages"] > 0
        assert report["included_messages"] > 0
        assert (
            report["included_messages"]
            + report["summarized_messages"]
            + report["dropped_messages"]
            == len(messages)
        )
        assert sum(budget.estimate_message(message) for message in sent) <= budget.max_tokens

    async def test_oversized_newest_turn_is_truncated_and_reported(self) -> None:
        recorder = DraftReplyRecorder()
        budget = ContextBudget(max_tokens=2000, tool_output_max_chars=400)
        graph = HandoffDraftGraph(
            ScriptedChatModel(responder=recorder), context_budget=budget
        ).compile()
        messages = [
            HumanMessage(content="早期约束 EARLY-2。"),
            AIMessage(content="长回答：" + ("乙" * 5000)),
            HumanMessage(content="最新约束：" + ("丙" * 5000)),
        ]

        result = await graph.ainvoke(
            {
                "messages": messages,
                "stage": "molecule",
                "active_skills": ["molecule_screening"],
                "artifacts": [],
                "instruction": "",
            }
        )

        sent = recorder.seen[0]
        text = self.prompt_text(sent)
        assert "EARLY-2" in text
        assert "最新约束" in text
        assert "已截断" in text
        assert "丙" * 2000 not in text
        assert sum(budget.estimate_message(message) for message in sent) <= budget.max_tokens
        report = result["context_report"]
        assert report["truncated_messages"] >= 1
        assert (
            report["included_messages"]
            + report["summarized_messages"]
            + report["dropped_messages"]
            == len(messages)
        )

    async def test_tool_call_block_stays_paired_when_tail_is_truncated(self) -> None:
        recorder = DraftReplyRecorder()
        budget = ContextBudget(max_tokens=1200, tool_output_max_chars=400)
        graph = HandoffDraftGraph(
            ScriptedChatModel(responder=recorder), context_budget=budget
        ).compile()
        messages: list[BaseMessage] = [
            HumanMessage(content="早期约束 TOOL-EARLY。"),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "compute_properties",
                        "args": {"smiles": ["CCO"]},
                        "id": "call-1",
                        "type": "tool_call",
                    }
                ],
            ),
            ToolMessage(
                content='{"ok": true, "result": "' + ("值" * 3000) + '"}',
                tool_call_id="call-1",
            ),
        ]

        result = await graph.ainvoke(
            {
                "messages": messages,
                "stage": "molecule",
                "active_skills": ["molecule_screening"],
                "artifacts": [],
                "instruction": "",
            }
        )

        sent = recorder.seen[0]
        assert sum(budget.estimate_message(message) for message in sent) <= budget.max_tokens
        tool_calls = [
            call.get("id")
            for message in sent
            if isinstance(message, AIMessage)
            for call in message.tool_calls
        ]
        tool_results = [
            message.tool_call_id for message in sent if isinstance(message, ToolMessage)
        ]
        assert tool_results
        assert set(tool_results) <= set(tool_calls)
        assert "TOOL-EARLY" in self.prompt_text(sent)
        assert result["context_report"]["truncated_messages"] >= 1


class TestHandoffDraftRunnerContextReport:
    async def test_runner_attaches_context_report_without_leaking_upstream_text(self) -> None:
        session_id = uuid4()
        recorder = DraftReplyRecorder()
        graph = ReActGraph(ScriptedChatModel(), checkpointer=InMemorySaver()).compile()
        config = {"configurable": {"thread_id": str(session_id)}}
        messages: list[BaseMessage] = [
            HumanMessage(content="早期关键约束：避免含氟添加剂 ZETA-91。"),
            *[
                HumanMessage(content=f"第 {index} 轮讨论：比较候选方案 {index}。" * 8)
                for index in range(1, 41)
            ],
            HumanMessage(content="最后补充：优先成膜性能 RECENT-88。"),
        ]
        await graph.aupdate_state(
            config, {"messages": messages, "stage": "molecule", "artifacts": []}
        )
        runner = HandoffDraftRunner(
            graph,
            HandoffDraftGraph(
                ScriptedChatModel(responder=recorder),
                context_budget=ContextBudget(max_tokens=3000, tool_output_max_chars=400),
            ).compile(),
            SkillRegistry.default(),
        )

        draft = await runner.draft(session_id, "优先考虑成膜性能")

        assert draft.context_report.total_messages == len(messages)
        assert draft.context_report.max_tokens == 3000
        assert (
            draft.context_report.included_messages
            + draft.context_report.summarized_messages
            + draft.context_report.dropped_messages
            == len(messages)
        )
        assert draft.context_report.has_information_loss
        assert "ZETA-91" in "\n".join(
            str(message.content) for message in recorder.seen[0]
        )
        assert "ZETA-91" not in draft.model_dump_json()
        assert "RECENT-88" not in draft.model_dump_json()


class TestUnansweredToolCallDraftContext:
    def unanswered_tool_call_turn(self) -> AIMessage:
        return AIMessage(
            content="我先调用工具计算物性。",
            tool_calls=[
                {
                    "name": "compute_properties",
                    "args": {"smiles": ["CCO"]},
                    "id": "call-unanswered-1",
                    "type": "tool_call",
                }
            ],
            invalid_tool_calls=[
                {
                    "name": "compute_properties",
                    "args": "{not-json",
                    "id": "call-invalid-1",
                    "error": "bad args",
                    "type": "invalid_tool_call",
                }
            ],
            additional_kwargs={"tool_calls": [{"id": "call-unanswered-1"}]},
        )

    def assert_no_dangling_tool_calls(self, messages: list[BaseMessage]) -> None:
        assert [message for message in messages if isinstance(message, ToolMessage)] == []
        for message in messages:
            if isinstance(message, AIMessage):
                assert message.tool_calls == []
                assert message.invalid_tool_calls == []
                assert "tool_calls" not in message.additional_kwargs

    def test_builder_keeps_unanswered_text_without_tool_calls(self) -> None:
        budget = ContextBudget(max_tokens=4000, tool_output_max_chars=400)
        builder = HandoffDraftContextBuilder(budget)
        messages: list[BaseMessage] = [
            HumanMessage(content="请计算候选分子的物性。"),
            self.unanswered_tool_call_turn(),
        ]

        context = builder.build("你是交接草稿助手。", messages)

        self.assert_no_dangling_tool_calls(context.messages)
        kept = next(
            message
            for message in context.messages
            if isinstance(message, AIMessage) and "我先调用工具计算物性。" in str(message.content)
        )
        assert kept.tool_calls == []
        assert kept.invalid_tool_calls == []

    async def test_rendered_draft_messages_drop_orphan_tool_calls(self) -> None:
        recorder = DraftReplyRecorder()
        budget = ContextBudget(max_tokens=4000, tool_output_max_chars=400)
        graph = HandoffDraftGraph(
            ScriptedChatModel(responder=recorder), context_budget=budget
        ).compile()
        messages: list[BaseMessage] = [
            HumanMessage(content="请计算候选分子的物性。"),
            self.unanswered_tool_call_turn(),
        ]

        await graph.ainvoke(
            {
                "messages": messages,
                "stage": "molecule",
                "active_skills": ["molecule_screening"],
                "artifacts": [],
                "instruction": "",
            }
        )

        sent = recorder.seen[0]
        self.assert_no_dangling_tool_calls(sent)
        assert any(
            isinstance(message, AIMessage) and "我先调用工具计算物性。" in str(message.content)
            for message in sent
        )
