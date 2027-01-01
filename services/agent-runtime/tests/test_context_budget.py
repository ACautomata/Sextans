from __future__ import annotations

import asyncio
import json
import logging
from typing import Any
from uuid import uuid4

import pytest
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
from runtime.app.config import Settings
from runtime.app.context import ContextBudget
from runtime.app.graph import ReActGraph
from runtime.app.handoff.draft import HandoffDraftGraph
from runtime.app.llm import ScriptedChatModel, ScriptedToolModel
from runtime.app.review.classifier import ScriptedReviewClassifier
from runtime.app.review.model import ClassifierVerdict
from runtime.app.review.policy import ReviewPolicy
from runtime.app.review.rules import DeterministicReviewRules
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.catalog import ToolCatalog, ToolDefinition
from runtime.app.skills.registry import SkillRegistry
from sextans.contracts import (
    ReviewDecision,
    RuntimeMessage,
    RuntimeRunRequest,
    SSEEventType,
)


class FakeEventWriter:
    def __init__(self) -> None:
        self.events: list[tuple[str, SSEEventType, dict[str, Any]]] = []

    async def emit(self, session_id, event_type, data) -> str:
        self.events.append((str(session_id), event_type, data))
        return str(len(self.events))


class RecordingResponder:
    def __init__(self, reply: str = "已收到你的消息") -> None:
        self.reply = reply
        self.seen: list[list[BaseMessage]] = []

    def __call__(self, messages: list[BaseMessage]) -> str:
        self.seen.append(list(messages))
        return self.reply


class ToolCallingModel(BaseChatModel):
    """Emits one search_compounds call, then a final reply, recording every prompt."""

    seen: list[list[BaseMessage]] = Field(default_factory=list)
    tool_name: str = "search_compounds"
    tool_args: dict[str, Any] = Field(default_factory=lambda: {"query": "碳酸乙烯酯", "top_k": 3})

    @property
    def _llm_type(self) -> str:
        return "tool-calling-fake"

    def bind_tools(self, tools, **kwargs):
        return self

    def _turn(self, messages: list[BaseMessage]) -> AIMessage:
        self.seen.append(list(messages))
        if any(m.type == "tool" for m in messages):
            return AIMessage(content="已整理完成")
        return AIMessage(
            content="",
            tool_calls=[
                {
                    "name": self.tool_name,
                    "args": self.tool_args,
                    "id": "call-1",
                }
            ],
        )

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=self._turn(messages))])

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        message = self._turn(messages)
        if message.tool_calls:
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
                        for index, call in enumerate(message.tool_calls)
                    ],
                )
            )
            return
        yield ChatGenerationChunk(message=AIMessageChunk(content=str(message.content)))


class TestContextBudget:
    def make_request(
        self, text: str = "找适合高镍三元电解液的成膜添加剂", session_id=None
    ) -> RuntimeRunRequest:
        return RuntimeRunRequest(
            session_id=session_id or uuid4(),
            tenant_id=uuid4(),
            user_id=uuid4(),
            stage="molecule",
            message=RuntimeMessage(id=uuid4(), seq=1, content=[{"type": "text", "text": text}]),
            request_id="req-context",
            active_skills=["molecule_screening"],
        )

    def make_context_settings(self, environ: dict[str, str] | None = None) -> Settings:
        base = {
            "INTERNAL_JWT_SECRET": "injected-secret",
            "ALLOW_DEV_DEFAULTS": "true",
            "LLM_PROVIDER": "scripted",
        }
        return Settings.from_env({**base, **(environ or {})})

    def prompt_text(self, messages: list[BaseMessage]) -> str:
        return "\n".join(str(message.content) for message in messages)

    def test_settings_expose_context_budget_from_env(self) -> None:
        settings = self.make_context_settings(
            {"CONTEXT_MAX_TOKENS": "1200", "TOOL_OUTPUT_MAX_CHARS": "800"}
        )
        assert settings.context_max_tokens == 1200
        assert settings.tool_output_max_chars == 800

    def test_default_context_budget_keeps_normal_sessions_intact(self) -> None:
        settings = self.make_context_settings()
        assert settings.context_max_tokens >= 8000
        assert settings.tool_output_max_chars >= 4000

    async def test_long_conversation_trims_old_turns_instead_of_overflowing(self) -> None:
        recorder = RecordingResponder()
        model = ScriptedChatModel(responder=recorder)
        graph = ReActGraph(
            model,
            catalog=ToolCatalog([]),
            checkpointer=InMemorySaver(),
            context_budget=ContextBudget(max_tokens=2200, tool_output_max_chars=400),
        ).compile()
        writer = FakeEventWriter()
        session_id = uuid4()
        turns = [f"第{index}轮：" + ("旧历史内容" * 40) for index in range(1, 8)]
        for index, text in enumerate(turns, start=1):
            request = self.make_request(text, session_id=session_id)
            await RunOrchestrator(graph, writer).run(request, f"run-{index}")

        assert len(recorder.seen) == len(turns)
        last_prompt = recorder.seen[-1]
        assert last_prompt[0].type == "system"
        assert "分子筛查" in str(last_prompt[0].content)
        humans = [m for m in last_prompt if isinstance(m, HumanMessage)]
        assert humans[-1].content == turns[-1]
        assert 1 <= len(humans) < len(turns)
        text = self.prompt_text(last_prompt)
        assert turns[0] not in text
        assert turns[-1] in text
        assert not [e for e in writer.events if e[1] == SSEEventType.ERROR]
        assert len([e for e in writer.events if e[1] == SSEEventType.MESSAGE_COMPLETED]) == len(
            turns
        )

    async def test_context_trimming_keeps_tool_call_blocks_consistent(self) -> None:
        recorder = RecordingResponder(reply="新回答")
        model = ScriptedChatModel(responder=recorder)
        graph = ReActGraph(
            model,
            catalog=ToolCatalog([]),
            checkpointer=InMemorySaver(),
            context_budget=ContextBudget(max_tokens=2400, tool_output_max_chars=400),
        ).compile()
        messages: list[BaseMessage] = [
            HumanMessage(content="旧问题：" + ("甲" * 3000)),
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "search_compounds", "args": {"query": "旧"}, "id": "call-old"}
                ],
            ),
            ToolMessage(
                content=json.dumps({"ok": True, "result": "旧结果"}, ensure_ascii=False),
                tool_call_id="call-old",
                name="search_compounds",
            ),
            AIMessage(content="旧回答：" + ("乙" * 50)),
            HumanMessage(content="新问题：" + ("丙" * 100)),
        ]
        await graph.ainvoke(
            {
                "messages": messages,
                "stage": "molecule",
                "active_skills": [],
                "available_skills": [],
                "session_id": str(uuid4()),
                "tenant_id": str(uuid4()),
                "user_id": str(uuid4()),
                "run_id": "run-context-history",
                "artifacts": [],
                "review_mode": "auto",
                "tool_call_times": [],
            },
            config={"configurable": {"thread_id": str(uuid4())}},
        )
        sent = recorder.seen[0]
        assert sent[0].type == "system"
        assert isinstance(sent[-1], HumanMessage)
        assert str(sent[-1].content).startswith("新问题")
        assert "旧问题" not in self.prompt_text(sent)
        tool_indices = [index for index, m in enumerate(sent) if isinstance(m, ToolMessage)]
        assert tool_indices, "工具调用块应完整保留"
        for index in tool_indices:
            assert isinstance(sent[index - 1], AIMessage)
            call_ids = [call["id"] for call in sent[index - 1].tool_calls]
            assert sent[index].tool_call_id in call_ids
        for index, message in enumerate(sent):
            if isinstance(message, AIMessage) and message.tool_calls:
                following = [m for m in sent[index + 1 :] if isinstance(m, ToolMessage)]
                call_ids = {call["id"] for call in message.tool_calls}
                assert call_ids <= {m.tool_call_id for m in following}

    async def test_tight_budget_drops_tool_block_without_orphan_tool_message(self) -> None:
        recorder = RecordingResponder(reply="新回答")
        model = ScriptedChatModel(responder=recorder)
        graph = ReActGraph(
            model,
            catalog=ToolCatalog([]),
            checkpointer=InMemorySaver(),
            context_budget=ContextBudget(max_tokens=2400, tool_output_max_chars=5000),
        ).compile()
        messages: list[BaseMessage] = [
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "search_compounds", "args": {"query": "旧"}, "id": "call-old"}
                ],
            ),
            ToolMessage(
                content=json.dumps({"ok": True, "result": "结" * 3000}, ensure_ascii=False),
                tool_call_id="call-old",
                name="search_compounds",
            ),
            HumanMessage(content="新问题：" + ("丙" * 50)),
        ]
        await graph.ainvoke(
            {
                "messages": messages,
                "stage": "molecule",
                "active_skills": [],
                "available_skills": [],
                "session_id": str(uuid4()),
                "tenant_id": str(uuid4()),
                "user_id": str(uuid4()),
                "run_id": "run-context-history",
                "artifacts": [],
                "review_mode": "auto",
                "tool_call_times": [],
            },
            config={"configurable": {"thread_id": str(uuid4())}},
        )
        sent = recorder.seen[0]
        assert sent[0].type == "system"
        assert isinstance(sent[-1], HumanMessage)
        assert not any(isinstance(m, ToolMessage) for m in sent)
        assert not any(isinstance(m, AIMessage) and m.tool_calls for m in sent)

    async def test_oversized_latest_tool_output_is_truncated_within_budget(self) -> None:
        recorder = RecordingResponder(reply="新回答")
        model = ScriptedChatModel(responder=recorder)
        graph = ReActGraph(
            model,
            catalog=ToolCatalog([]),
            checkpointer=InMemorySaver(),
            context_budget=ContextBudget(
                max_tokens=2000, tool_output_max_chars=5000, mcp_tool_names=frozenset()
            ),
        ).compile()
        huge = "数据" * 4000
        messages: list[BaseMessage] = [
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "search_compounds", "args": {"query": "大"}, "id": "call-big"}
                ],
            ),
            ToolMessage(
                content=json.dumps({"ok": True, "items": huge}, ensure_ascii=False),
                tool_call_id="call-big",
                name="search_compounds",
            ),
        ]
        await graph.ainvoke(
            {
                "messages": messages,
                "stage": "molecule",
                "active_skills": [],
                "available_skills": [],
                "session_id": str(uuid4()),
                "tenant_id": str(uuid4()),
                "user_id": str(uuid4()),
                "run_id": "run-context-history",
                "artifacts": [],
                "review_mode": "auto",
                "tool_call_times": [],
            },
            config={"configurable": {"thread_id": str(uuid4())}},
        )
        sent = recorder.seen[0]
        tool_messages = [m for m in sent if isinstance(m, ToolMessage)]
        assert len(tool_messages) == 1
        assert tool_messages[0].tool_call_id == "call-big"
        assert len(str(tool_messages[0].content)) < len(huge)
        assert "截断" in str(tool_messages[0].content)
        assert isinstance(sent[sent.index(tool_messages[0]) - 1], AIMessage)

    async def test_tool_output_longer_than_limit_is_retained_in_state_and_truncated_for_llm(
        self,
    ) -> None:
        model = ToolCallingModel(
            tool_name="local_summary",
            tool_args={},
        )
        model.seen = []
        huge_payload = {
            "ok": True,
            "schema_version": "1",
            "query": "碳酸乙烯酯",
            "items": [
                {"compound_id": f"c{index}", "name": "碳酸乙烯酯", "note": "说明" * 200}
                for index in range(20)
            ],
            "total": 20,
        }
        writer = FakeEventWriter()
        catalog = ToolCatalog(
            [
                ToolDefinition(
                    name="local_summary", mcp_server="runtime", args_schema={"type": "object"}
                )
            ]
        )
        graph = ReActGraph(
            model,
            tools={"local_summary": lambda args: huge_payload},
            catalog=catalog,
            checkpointer=InMemorySaver(),
            events=writer,
            context_budget=ContextBudget(
                max_tokens=80000,
                tool_output_max_chars=600,
                mcp_tool_names=frozenset({"search_compounds"}),
            ),
        ).compile()
        request = self.make_request().model_copy(update={"allowed_tools": ["local_summary"]})
        await RunOrchestrator(graph, writer).run(request, "run-tool")

        snapshot = await graph.aget_state({"configurable": {"thread_id": str(request.session_id)}})
        tool_message = next(m for m in snapshot.values["messages"] if isinstance(m, ToolMessage))
        assert json.loads(tool_message.content) == huge_payload
        assert len(tool_message.content) > 600
        assert len(model.seen[-1]) >= 3
        sent_tool = next(m for m in model.seen[-1] if isinstance(m, ToolMessage))
        assert len(sent_tool.content) <= 600
        parsed = json.loads(sent_tool.content)
        assert parsed["truncated"] is True
        assert parsed["original_chars"] == len(tool_message.content)

        completed = next(e for e in writer.events if e[1] == SSEEventType.TOOL_CALL_COMPLETED)
        assert completed[2]["output"] == huge_payload

    async def test_mcp_tool_result_enters_model_prompt_complete_without_hidden_truncation(
        self,
    ) -> None:
        model = ToolCallingModel(tool_name="search_compounds")
        model.seen = []
        huge_payload = {
            "ok": True,
            "schema_version": "1",
            "query": "碳酸乙烯酯",
            "items": [
                {"compound_id": f"c{index}", "name": "碳酸乙烯酯", "note": "说明" * 200}
                for index in range(40)
            ],
            "tail_marker": "尾部完整标记-END",
        }
        full = json.dumps(huge_payload, ensure_ascii=False)
        assert len(full) > 12000
        writer = FakeEventWriter()
        graph = ReActGraph(
            model,
            tools={"search_compounds": lambda args: huge_payload},
            checkpointer=InMemorySaver(),
            events=writer,
            context_budget=ContextBudget(
                max_tokens=80000,
                tool_output_max_chars=600,
                mcp_tool_names=frozenset({"search_compounds"}),
            ),
        ).compile()
        request = self.make_request()
        await RunOrchestrator(graph, writer).run(request, "run-mcp-full-prompt")

        snapshot = await graph.aget_state({"configurable": {"thread_id": str(request.session_id)}})
        tool_message = next(m for m in snapshot.values["messages"] if isinstance(m, ToolMessage))
        assert tool_message.content == full
        sent_tool = next(m for m in model.seen[-1] if isinstance(m, ToolMessage))
        assert sent_tool.content == full
        assert json.loads(sent_tool.content)["tail_marker"] == "尾部完整标记-END"
        assert "truncated" not in json.loads(sent_tool.content)

    async def prompt_messages_for_budget(self, budget: ContextBudget) -> list[BaseMessage]:
        catalog = ToolCatalog(
            [
                ToolDefinition(
                    name="search_compounds",
                    mcp_server="compound",
                    args_schema={"type": "object"},
                ),
                ToolDefinition(
                    name="local_summary",
                    mcp_server="runtime",
                    args_schema={"type": "object"},
                ),
            ]
        )
        payload = {
            "ok": True,
            "rows": [{"id": index, "note": "完整数据" * 30} for index in range(20)],
            "tail_marker": "尾部完整标记-END",
        }
        seen: list[list[BaseMessage]] = []

        def turn_builder(messages, _index, _session_id):
            seen.append(list(messages))
            tool_ids = {
                message.tool_call_id
                for message in messages
                if isinstance(message, ToolMessage)
            }
            if "call-mcp" not in tool_ids:
                return AIMessage(
                    content="",
                    tool_calls=[{"name": "search_compounds", "args": {}, "id": "call-mcp"}],
                )
            if "call-local" not in tool_ids:
                return AIMessage(
                    content="",
                    tool_calls=[{"name": "local_summary", "args": {}, "id": "call-local"}],
                )
            return AIMessage(content="已整理完成")

        writer = FakeEventWriter()
        graph = ReActGraph(
            ScriptedToolModel(turn_builder=turn_builder),
            tools={
                "search_compounds": lambda args: payload,
                "local_summary": lambda args: payload,
            },
            catalog=catalog,
            checkpointer=InMemorySaver(),
            events=writer,
            context_budget=budget,
        ).compile()
        request = self.make_request().model_copy(
            update={"allowed_tools": ["search_compounds", "local_summary"]}
        )
        await RunOrchestrator(graph, writer).run(request, "run-mixed-mcp-names")
        return seen[-1]

    async def test_react_graph_supplies_catalog_mcp_names_when_budget_omits_them(self) -> None:
        sent = await self.prompt_messages_for_budget(
            ContextBudget(max_tokens=80000, tool_output_max_chars=600)
        )
        by_call_id = {
            message.tool_call_id: message
            for message in sent
            if isinstance(message, ToolMessage)
        }
        mcp_content = str(by_call_id["call-mcp"].content)
        local_payload = json.loads(str(by_call_id["call-local"].content))
        assert len(mcp_content) > 600
        assert json.loads(mcp_content)["tail_marker"] == "尾部完整标记-END"
        assert "truncated" not in json.loads(mcp_content)
        assert local_payload["truncated"] is True
        assert local_payload["tool"] == "local_summary"
        assert len(str(by_call_id["call-local"].content)) <= 600

    async def test_react_graph_respects_explicit_empty_mcp_names_on_budget(self) -> None:
        sent = await self.prompt_messages_for_budget(
            ContextBudget(max_tokens=80000, tool_output_max_chars=600, mcp_tool_names=frozenset())
        )
        by_call_id = {
            message.tool_call_id: message
            for message in sent
            if isinstance(message, ToolMessage)
        }
        assert json.loads(str(by_call_id["call-mcp"].content))["truncated"] is True
        assert json.loads(str(by_call_id["call-local"].content))["truncated"] is True

    def test_mcp_tool_result_not_truncated_under_token_pressure_but_non_mcp_is(self) -> None:
        budget = ContextBudget(
            max_tokens=6000,
            tool_output_max_chars=500,
            mcp_tool_names=frozenset({"search_compounds"}),
        )
        mcp_text = json.dumps(
            {"ok": True, "rows": ["甲" * 100 for _ in range(300)]}, ensure_ascii=False
        )
        non_mcp_text = json.dumps(
            {"ok": True, "rows": ["乙" * 100 for _ in range(300)]}, ensure_ascii=False
        )
        messages: list[BaseMessage] = [
            HumanMessage(content="开始查询"),
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "search_compounds", "args": {}, "id": "call-mcp"},
                ],
            ),
            ToolMessage(content=mcp_text, tool_call_id="call-mcp", name="search_compounds"),
        ]
        window = budget.fit("简短系统提示", messages)
        sent_mcp = next(
            m
            for m in window.messages
            if isinstance(m, ToolMessage) and m.tool_call_id == "call-mcp"
        )
        assert sent_mcp.content == mcp_text

        non_mcp_window = budget.fit(
            "简短系统提示",
            [
                AIMessage(
                    content="",
                    tool_calls=[{"name": "generate_interface", "args": {}, "id": "call-local"}],
                ),
                ToolMessage(
                    content=non_mcp_text, tool_call_id="call-local", name="generate_interface"
                ),
            ],
        )
        sent_non_mcp = next(m for m in non_mcp_window.messages if isinstance(m, ToolMessage))
        assert len(str(sent_non_mcp.content)) < len(non_mcp_text)
        assert "截断" in str(sent_non_mcp.content)

    async def test_handoff_draft_trims_old_messages_to_budget(self) -> None:
        draft = {
            "prompt": "基于上游候选分子筛选满足高镍三元电解液要求的配方。",
            "payload": {
                "candidates": [
                    {
                        "molecule_id": "M-001",
                        "smiles": "O=S1(=O)CCCO1",
                        "name": "1,3-丙烷磺酸内酯",
                        "properties": {"homo_ev": -7.1},
                        "rank": 1,
                        "rationale": "成膜性能好",
                    }
                ],
                "criteria": {"weights": {"homo_ev": -1.0}},
                "evidence_refs": ["P-1"],
            },
            "artifact_refs": [],
            "suggested_skills": ["molecule_screening"],
            "redaction_notes": [],
        }
        recorder = RecordingResponder(reply=json.dumps(draft, ensure_ascii=False))
        model = ScriptedChatModel(responder=recorder)
        graph = HandoffDraftGraph(
            model,
            context_budget=ContextBudget(max_tokens=1800, tool_output_max_chars=400),
        ).compile()
        messages: list[BaseMessage] = [
            HumanMessage(content="最早的旧问题：" + ("甲" * 3000)),
            AIMessage(content="最早的旧回答：" + ("乙" * 3000)),
            HumanMessage(content="最近的问题：" + ("丙" * 100)),
        ]
        result = await graph.ainvoke(
            {
                "messages": messages,
                "stage": "molecule",
                "active_skills": ["molecule_screening"],
                "artifacts": [],
                "instruction": "优先考虑成膜性能",
            }
        )
        assert result["output"]["prompt"] == draft["prompt"]
        sent = recorder.seen[0]
        assert sent[0].type == "system"
        assert "交接文档草稿" in str(sent[0].content)
        assert isinstance(sent[-1], HumanMessage)
        assert "请生成交接文档草稿" in str(sent[-1].content)
        text = self.prompt_text(sent)
        # #91: the earliest turn is kept (truncated) instead of silently dropped, and the
        # omitted middle is condensed into a labelled excerpt digest.
        assert "最早的旧问题" in text
        assert "甲" * 500 not in text
        assert "最近的问题" in text
        budget = ContextBudget(max_tokens=1800, tool_output_max_chars=400)
        assert sum(budget.estimate_message(message) for message in sent) <= budget.max_tokens
        report = result["context_report"]
        assert report["total_messages"] == 3
        assert report["included_messages"] >= 2
        assert report["summarized_messages"] + report["dropped_messages"] >= 1

    async def test_trimmed_context_window_is_logged_with_counts(self, caplog) -> None:
        recorder = RecordingResponder(reply="新回答")
        graph = ReActGraph(
            ScriptedChatModel(responder=recorder),
            catalog=ToolCatalog([]),
            checkpointer=InMemorySaver(),
            context_budget=ContextBudget(max_tokens=800, tool_output_max_chars=400),
        ).compile()
        messages: list[BaseMessage] = [
            HumanMessage(content="旧问题：" + ("甲" * 2400)),
            HumanMessage(content="新问题：" + ("乙" * 100)),
        ]
        with caplog.at_level(logging.INFO, logger="runtime.app.execution.model_turn"):
            await graph.ainvoke(
                {
                    "messages": messages,
                    "session_id": str(uuid4()),
                    "tenant_id": str(uuid4()),
                    "user_id": str(uuid4()),
                    "run_id": "run-context-log",
                    "stage": "molecule",
                    "active_skills": [],
                    "available_skills": [],
                    "artifacts": [],
                    "review_mode": "auto",
                    "tool_call_times": [],
                },
                config={"configurable": {"thread_id": str(uuid4())}},
            )
        records = [
            record
            for record in caplog.records
            if record.name == "runtime.app.execution.model_turn"
            and getattr(record, "dropped_messages", 0) > 0
        ]
        assert records
        assert records[0].dropped_messages >= 1
        assert hasattr(records[0], "truncated_messages")

    def test_orphan_tool_call_block_is_excluded_from_the_prompt(self) -> None:
        budget = ContextBudget(max_tokens=10000, tool_output_max_chars=400)
        messages = [
            HumanMessage(content="开始工作"),
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "search_compounds", "args": {"query": "孤儿"}, "id": "call-orphan"}
                ],
            ),
            HumanMessage(content="取消后重新开始"),
        ]

        window = budget.fit("系统提示", messages)

        assert [message.type for message in window.messages] == ["human", "human"]
        assert "孤儿" not in self.prompt_text(window.messages)

    def test_partial_parallel_tool_results_keep_only_the_paired_call(self) -> None:
        budget = ContextBudget(max_tokens=10000, tool_output_max_chars=400)
        messages = [
            HumanMessage(content="并行工具调用"),
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "search_compounds", "args": {"query": "甲"}, "id": "call-a"},
                    {"name": "search_compounds", "args": {"query": "乙"}, "id": "call-b"},
                ],
            ),
            ToolMessage(
                content='{"ok": true, "result": "甲结果"}',
                tool_call_id="call-a",
                name="search_compounds",
            ),
            HumanMessage(content="继续"),
        ]

        window = budget.fit("系统提示", messages)

        sent = window.messages
        assert [message.type for message in sent] == ["human", "ai", "tool", "human"]
        calls = [
            call["id"]
            for message in sent
            if isinstance(message, AIMessage)
            for call in message.tool_calls
        ]
        results = [message.tool_call_id for message in sent if isinstance(message, ToolMessage)]
        assert calls == results == ["call-a"]
        assert "乙" not in self.prompt_text(sent)

    def test_orphan_and_mismatched_tool_results_never_enter_the_prompt(self) -> None:
        budget = ContextBudget(max_tokens=10000, tool_output_max_chars=400)
        messages = [
            HumanMessage(content="开始"),
            AIMessage(
                content="",
                tool_calls=[{"name": "search_compounds", "args": {"query": "甲"}, "id": "call-a"}],
            ),
            ToolMessage(
                content='{"ok": true, "result": "别处结果"}',
                tool_call_id="call-b",
                name="search_compounds",
            ),
            HumanMessage(content="继续"),
        ]

        window = budget.fit("系统提示", messages)

        assert not any(
            isinstance(message, AIMessage) and message.tool_calls for message in window.messages
        )
        assert not any(isinstance(message, ToolMessage) for message in window.messages)
        assert [message.content for message in window.messages] == ["开始", "继续"]

    def test_complete_tool_call_block_is_preserved_unchanged(self) -> None:
        budget = ContextBudget(max_tokens=10000, tool_output_max_chars=400)
        assistant = AIMessage(
            content="",
            tool_calls=[
                {"name": "search_compounds", "args": {"query": "甲"}, "id": "call-a"},
                {"name": "search_compounds", "args": {"query": "乙"}, "id": "call-b"},
            ],
        )
        result_a = ToolMessage(
            content='{"ok": true, "result": "甲结果"}',
            tool_call_id="call-a",
            name="search_compounds",
        )
        result_b = ToolMessage(
            content='{"ok": true, "result": "乙结果"}',
            tool_call_id="call-b",
            name="search_compounds",
        )
        messages = [
            HumanMessage(content="并行工具调用"),
            assistant,
            result_b,
            result_a,
            HumanMessage(content="继续"),
        ]

        window = budget.fit("系统提示", messages)

        assert window.messages == messages
        assert window.messages[2].tool_call_id == "call-b"
        assert window.messages[3].tool_call_id == "call-a"

    def test_partial_tool_block_drops_invalid_and_unpaired_calls(self) -> None:
        budget = ContextBudget(max_tokens=10000, tool_output_max_chars=400)
        messages = [
            HumanMessage(content="并行工具调用"),
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "search_compounds", "args": {"query": "甲"}, "id": "call-a"},
                    {"name": "search_compounds", "args": {"query": "乙"}, "id": "call-b"},
                ],
                invalid_tool_calls=[
                    {
                        "name": "search_compounds",
                        "args": "{bad",
                        "id": "call-bad",
                        "error": "bad json",
                    }
                ],
            ),
            ToolMessage(
                content='{"ok": true, "result": "甲结果"}',
                tool_call_id="call-a",
                name="search_compounds",
            ),
            HumanMessage(content="继续"),
        ]

        window = budget.fit("系统提示", messages)

        sent_ai = next(message for message in window.messages if isinstance(message, AIMessage))
        assert [call["id"] for call in sent_ai.tool_calls] == ["call-a"]
        assert sent_ai.invalid_tool_calls == []

    def test_invalid_tool_calls_without_results_are_not_sent(self) -> None:
        budget = ContextBudget(max_tokens=10000, tool_output_max_chars=400)
        messages = [
            HumanMessage(content="开始"),
            AIMessage(
                content="",
                invalid_tool_calls=[
                    {
                        "name": "search_compounds",
                        "args": "{bad",
                        "id": "call-bad",
                        "error": "bad json",
                    }
                ],
            ),
            HumanMessage(content="继续"),
        ]

        window = budget.fit("系统提示", messages)

        sent_ai = next(message for message in window.messages if isinstance(message, AIMessage))
        assert sent_ai.invalid_tool_calls == []

    def test_duplicate_tool_call_id_is_paired_once(self) -> None:
        budget = ContextBudget(max_tokens=10000, tool_output_max_chars=400)
        messages = [
            HumanMessage(content="开始"),
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "search_compounds", "args": {"query": "甲"}, "id": "call-a"},
                    {"name": "search_compounds", "args": {"query": "乙"}, "id": "call-a"},
                ],
            ),
            ToolMessage(
                content='{"ok": true, "result": "甲结果"}',
                tool_call_id="call-a",
                name="search_compounds",
            ),
            HumanMessage(content="继续"),
        ]

        window = budget.fit("系统提示", messages)

        sent = window.messages
        call_ids = [
            call["id"]
            for message in sent
            if isinstance(message, AIMessage)
            for call in message.tool_calls
        ]
        assert call_ids == ["call-a"]
        assert [message.tool_call_id for message in sent if isinstance(message, ToolMessage)] == [
            "call-a"
        ]

    def test_empty_tool_call_id_block_is_not_sent(self) -> None:
        budget = ContextBudget(max_tokens=10000, tool_output_max_chars=400)
        messages = [
            HumanMessage(content="开始"),
            AIMessage(
                content="",
                tool_calls=[{"name": "search_compounds", "args": {"query": "甲"}, "id": ""}],
            ),
            ToolMessage(
                content='{"ok": true, "result": "甲结果"}',
                tool_call_id="",
                name="search_compounds",
            ),
            HumanMessage(content="继续"),
        ]

        window = budget.fit("系统提示", messages)

        assert [message.type for message in window.messages] == ["human", "human"]

    async def test_interrupted_checkpoint_orphan_tool_call_is_not_sent_to_model(self) -> None:
        recorder = RecordingResponder(reply="已恢复")
        model = ScriptedChatModel(responder=recorder)
        graph = ReActGraph(
            model,
            catalog=ToolCatalog([]),
            checkpointer=InMemorySaver(),
            context_budget=ContextBudget(max_tokens=10000, tool_output_max_chars=400),
        ).compile()
        await graph.ainvoke(
            {
                "messages": [
                    HumanMessage(content="开始"),
                    AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "search_compounds",
                                "args": {"query": "中断的调用"},
                                "id": "call-orphan",
                            }
                        ],
                    ),
                ],
                "stage": None,
                "session_kind": "research_task",
                "active_skills": [],
                "available_skills": [],
                "session_id": str(uuid4()),
                "tenant_id": str(uuid4()),
                "user_id": str(uuid4()),
                "run_id": "run-orphan-checkpoint",
                "artifacts": [],
                "review_mode": "auto",
                "tool_call_times": [],
            },
            config={"configurable": {"thread_id": str(uuid4())}},
        )

        sent = recorder.seen[0]
        assert not any(isinstance(message, AIMessage) and message.tool_calls for message in sent)
        assert any(
            isinstance(message, HumanMessage) and message.content == "开始" for message in sent
        )

    def assert_tool_call_pairing(self, messages: list[BaseMessage]) -> None:
        for index, message in enumerate(messages):
            if isinstance(message, AIMessage):
                assert message.invalid_tool_calls == []
            if isinstance(message, AIMessage) and message.tool_calls:
                call_ids = [call["id"] for call in message.tool_calls]
                assert all(call_ids)
                assert len(call_ids) == len(set(call_ids))
                results: list[ToolMessage] = []
                cursor = index + 1
                while cursor < len(messages) and isinstance(messages[cursor], ToolMessage):
                    results.append(messages[cursor])
                    cursor += 1
                assert [result.tool_call_id for result in results] == call_ids
                assert len(results) == len(call_ids)
            if isinstance(message, ToolMessage):
                cursor = index - 1
                while cursor >= 0 and isinstance(messages[cursor], ToolMessage):
                    cursor -= 1
                assert cursor >= 0
                owner = messages[cursor]
                assert isinstance(owner, AIMessage)
                assert message.tool_call_id in {call["id"] for call in owner.tool_calls}

    def test_budget_trimming_preserves_tool_call_pairing(self) -> None:
        messages: list[BaseMessage] = [
            HumanMessage(content="旧问题：" + ("甲" * 80)),
            AIMessage(
                content="",
                tool_calls=[{"name": "search_compounds", "args": {"query": "旧"}, "id": "call-1"}],
            ),
            ToolMessage(
                content='{"ok": true, "result": "旧结果"}',
                tool_call_id="call-1",
                name="search_compounds",
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "search_compounds", "args": {"query": "孤儿"}, "id": "call-orphan"}
                ],
            ),
            HumanMessage(content="中间问题"),
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "search_compounds", "args": {"query": "甲"}, "id": "call-a"},
                    {"name": "search_compounds", "args": {"query": "乙"}, "id": "call-b"},
                ],
            ),
            ToolMessage(
                content='{"ok": true, "result": "甲结果"}',
                tool_call_id="call-a",
                name="search_compounds",
            ),
            HumanMessage(content="新问题：" + ("乙" * 20)),
        ]

        for max_tokens in (40, 80, 120, 200, 400, 800, 2000, 10000):
            window = ContextBudget(max_tokens=max_tokens, tool_output_max_chars=200).fit(
                "系统提示", messages
            )

            self.assert_tool_call_pairing(window.messages)
            assert window.messages[-1].type == "human"
            sent_text = str(window.messages)
            assert "孤儿" not in sent_text
            assert "call-b" not in sent_text
            assert "乙结果" not in sent_text

    @pytest.mark.parametrize("mode", ["ordinary", "goal_cancel", "goal_timeout"])
    async def test_interrupted_call_history_on_next_message(self, mode) -> None:
        writer = FakeEventWriter()
        seen: list[list[BaseMessage]] = []
        turns = 0

        def build_turn(messages, _index, _session_id):
            nonlocal turns
            turns += 1
            seen.append(list(messages))
            if turns == 1:
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "search_compounds",
                            "args": {"query": "取消前的调用"},
                            "id": "call-cancelled",
                        }
                    ],
                )
            return AIMessage(content="已恢复")

        tool_started = asyncio.Event()

        async def blocking_search(_args: dict[str, Any]) -> dict[str, Any]:
            tool_started.set()
            await asyncio.sleep(30)
            return {"ok": True}

        scripted = ScriptedToolModel(turn_builder=build_turn)
        graph = ReActGraph(
            scripted,
            tools={"search_compounds": blocking_search},
            checkpointer=InMemorySaver(),
            events=writer,
            context_budget=ContextBudget(max_tokens=20000, tool_output_max_chars=400),
        ).compile()
        orchestrator = RunOrchestrator(
            graph, writer, run_timeout_seconds=1 if mode == "goal_timeout" else 300
        )
        session_id = uuid4()
        request = self.make_request("开始查询", session_id=session_id)
        if mode != "ordinary":
            request.session_kind = "research_task"
            request.goal = {
                "id": str(uuid4()), "status": "running", "objective": "检索", "revision": 1
            }
        task = asyncio.create_task(orchestrator.run(request, "run-cancel"))
        await asyncio.wait_for(tool_started.wait(), timeout=2)
        if mode == "goal_timeout":
            await task
        else:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        config = {"configurable": {"thread_id": str(session_id)}}
        snapshot = await graph.aget_state(config)
        saved = snapshot.values["messages"]
        assert any(isinstance(message, AIMessage) and message.tool_calls for message in saved)
        assert not any(isinstance(message, ToolMessage) for message in saved)

        await orchestrator.run(
            self.make_request("取消后继续", session_id=session_id), "run-cancel-followup"
        )

        sent = seen[-1]
        self.assert_tool_call_pairing(sent)
        if mode == "ordinary":
            assert not any(isinstance(m, AIMessage) and m.tool_calls for m in sent)
            assert not any(isinstance(message, ToolMessage) for message in sent)
            assert "取消前的调用" not in str(sent)
        else:
            results = [m for m in sent if isinstance(m, ToolMessage)]
            assert len(results) == 1 and results[0].status == "error"
            assert "unknown" in results[0].content
        assert any(
            isinstance(message, HumanMessage) and message.content == "取消后继续"
            for message in sent
        )
        assert any(
            isinstance(message, HumanMessage) and message.content == "开始查询" for message in sent
        )
        resaved = (await graph.aget_state(config)).values["messages"]
        assert any(isinstance(message, AIMessage) and message.tool_calls for message in resaved)

    async def test_stopped_interrupted_session_orphan_tool_call_is_not_sent_to_model(
        self,
    ) -> None:
        writer = FakeEventWriter()
        seen: list[list[BaseMessage]] = []
        turns = 0
        executed: list[dict[str, Any]] = []

        def build_turn(messages, _index, _session_id):
            nonlocal turns
            turns += 1
            seen.append(list(messages))
            if turns == 1:
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "search_compounds",
                            "args": {"query": "等待确认的调用"},
                            "id": "call-gated",
                        }
                    ],
                )
            return AIMessage(content="已恢复")

        def search(args: dict[str, Any]) -> dict[str, Any]:
            executed.append(args)
            return {"ok": True}

        skills = SkillRegistry.default()
        catalog = ToolCatalog.default()
        classifier = ScriptedReviewClassifier(
            {"search_compounds": ClassifierVerdict(ReviewDecision.ESCALATE, "需人工确认")}
        )
        policy = ReviewPolicy(DeterministicReviewRules.default(skills, catalog), classifier)
        graph = ReActGraph(
            ScriptedToolModel(turn_builder=build_turn),
            tools={"search_compounds": search},
            checkpointer=InMemorySaver(),
            policy=policy,
            skills=skills,
            catalog=catalog,
            events=writer,
            context_budget=ContextBudget(max_tokens=20000, tool_output_max_chars=400),
        ).compile()
        orchestrator = RunOrchestrator(graph, writer)
        session_id = uuid4()
        await orchestrator.run(self.make_request("开始查询", session_id=session_id), "run-gate")
        config = {"configurable": {"thread_id": str(session_id)}}
        snapshot = await graph.aget_state(config)
        assert snapshot.interrupts
        saved = snapshot.values["messages"]
        assert any(isinstance(message, AIMessage) and message.tool_calls for message in saved)
        assert not any(isinstance(message, ToolMessage) for message in saved)
        assert executed == []

        await orchestrator.run(
            self.make_request("停止后继续", session_id=session_id), "run-after-stop"
        )

        sent = seen[-1]
        self.assert_tool_call_pairing(sent)
        assert not any(isinstance(message, AIMessage) and message.tool_calls for message in sent)
        assert not any(isinstance(message, ToolMessage) for message in sent)
        assert "等待确认的调用" not in str(sent)
        assert any(
            isinstance(message, HumanMessage) and message.content == "停止后继续"
            for message in sent
        )
        assert executed == []

    async def test_partially_completed_tool_call_block_sends_only_paired_call(self) -> None:
        recorder = RecordingResponder(reply="已继续")
        model = ScriptedChatModel(responder=recorder)
        graph = ReActGraph(
            model,
            catalog=ToolCatalog([]),
            checkpointer=InMemorySaver(),
            context_budget=ContextBudget(max_tokens=10000, tool_output_max_chars=400),
        ).compile()
        await graph.ainvoke(
            {
                "messages": [
                    HumanMessage(content="并行执行两个查询"),
                    AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "search_compounds",
                                "args": {"query": "甲"},
                                "id": "call-a",
                            },
                            {
                                "name": "search_compounds",
                                "args": {"query": "乙"},
                                "id": "call-b",
                            },
                        ],
                    ),
                    ToolMessage(
                        content='{"ok": true, "result": "甲结果"}',
                        tool_call_id="call-a",
                        name="search_compounds",
                    ),
                ],
                "stage": None,
                "session_kind": "research_task",
                "active_skills": [],
                "available_skills": [],
                "session_id": str(uuid4()),
                "tenant_id": str(uuid4()),
                "user_id": str(uuid4()),
                "run_id": "run-partial-checkpoint",
                "artifacts": [],
                "review_mode": "auto",
                "tool_call_times": [],
            },
            config={"configurable": {"thread_id": str(uuid4())}},
        )

        sent = recorder.seen[0]
        self.assert_tool_call_pairing(sent)
        assistant = next(message for message in sent if isinstance(message, AIMessage))
        assert [call["id"] for call in assistant.tool_calls] == ["call-a"]
        results = [message.tool_call_id for message in sent if isinstance(message, ToolMessage)]
        assert results == ["call-a"]
        assert "乙" not in str(sent)


class TestContextBudgetEstimator:
    """Heuristic estimates stay at or above a recorded reference tokenizer.

    Reference tokenizer: OpenAI tiktoken 0.14.0, encoding ``o200k_base`` (GPT-4o
    byte-level BPE). It is a strong large-vocabulary tokenizer, so matching or
    exceeding its counts keeps the character heuristic conservative rather than
    systematically low. Each reference count is the recorded result of
    ``len(tiktoken.get_encoding("o200k_base").encode(sample))``; the runtime does
    not depend on any vendor tokenizer.
    """

    def test_estimates_are_not_below_reference_tokenizer(self) -> None:
        samples = (
            ("smiles_aspirin", "CC(=O)Oc1ccccc1C(=O)O", 16),
            ("smiles_ps", "O=S1(=O)CCCO1", 10),
            ("smiles_ec", "C1COC(=O)O1", 10),
            (
                "smiles_amide",
                "CC1(C)OB(OC1(C)C)c1ccc(cc1)S(=O)(=O)N1CCCC1",
                29,
            ),
            ("smiles_amino", "CC(C)(C)OC(=O)N1CCC(CC1)C(=O)O", 22),
            (
                "json_compounds",
                json.dumps(
                    {
                        "ok": True,
                        "schema_version": "1",
                        "query": "碳酸乙烯酯",
                        "items": [
                            {
                                "compound_id": f"c{index}",
                                "name": "碳酸乙烯酯",
                                "smiles": "C1COC(=O)O1",
                                "properties": {
                                    "homo_ev": -7.123,
                                    "lumo_ev": -1.456,
                                    "logp": 2.345,
                                    "tpsa": 43.21,
                                    "mw": 88.06,
                                    "hbd": 0,
                                    "hba": 3,
                                },
                            }
                            for index in range(5)
                        ],
                        "total": 5,
                    },
                    ensure_ascii=False,
                ),
                540,
            ),
            (
                "json_truncated",
                json.dumps(
                    {
                        "ok": True,
                        "truncated": True,
                        "tool": "search_compounds",
                        "original_chars": 12345,
                        "preview": (
                            '{"ok": true, "items": [{"compound_id": "c0", "name": "碳酸乙烯酯"'
                        ),
                    },
                    ensure_ascii=False,
                ),
                61,
            ),
            (
                "prop_table_md",
                "| compound_id | smiles | mw | homo_ev | lumo_ev | logp | tpsa |\n"
                "| --- | --- | --- | --- | --- | --- | --- |\n"
                "| c0 | CCO | 46.07 | -7.120 | -1.350 | -0.31 | 20.23 |\n"
                "| c1 | C1COC(=O)O1 | 88.06 | -7.432 | -1.213 | 0.12 | 43.21 |\n"
                "| c2 | CC(=O)Oc1ccccc1C(=O)O | 180.16 | -7.890 | -1.102 | 1.19 | 63.60 |\n",
                155,
            ),
            (
                "prop_table_csv",
                "compound_id,smiles,mw,homo_ev,lumo_ev,logp,tpsa\n"
                "c0,CCO,46.07,-7.120,-1.350,-0.31,20.23\n"
                "c1,C1COC(=O)O1,88.06,-7.432,-1.213,0.12,43.21\n",
                79,
            ),
            (
                "numeric_dense",
                "homo_ev=-7.123, lumo_ev=-1.456, logp=2.345, tpsa=43.21, mw=118.13, hbd=1, hba=3",
                46,
            ),
            (
                "toolcall_search",
                '{"name": "search_compounds", "args": {"query": "碳酸乙烯酯", "top_k": 3}, '
                '"id": "call-1"}',
                39,
            ),
            (
                "toolcall_props",
                '{"name": "compute_properties", "args": {"smiles": ["CCO", "CC(=O)O"], '
                '"properties": ["homo_ev", "lumo_ev"]}, "id": "call-7"}',
                48,
            ),
            (
                "cjk",
                "找适合高镍三元电解液的成膜添加剂，并比较候选分子的氧化稳定性与离子电导率。",
                33,
            ),
            (
                "english",
                "Find film-forming additives suitable for high-nickel ternary electrolyte "
                "and compare oxidative stability.",
                19,
            ),
        )
        budget = ContextBudget()
        ratios = []
        for name, text, reference in samples:
            estimate = budget.estimate_text(text)
            ratios.append(estimate / reference)
            assert estimate >= reference, f"{name}: estimated {estimate} < reference {reference}"
        assert sum(ratios) / len(ratios) > 1.0

    def test_tool_call_serialization_is_estimated_conservatively(self) -> None:
        calls = [
            (
                [
                    {
                        "name": "search_compounds",
                        "args": {"query": "碳酸乙烯酯", "top_k": 3},
                        "id": "call-1",
                    }
                ],
                41,
            ),
            (
                [
                    {
                        "name": "compute_properties",
                        "args": {
                            "smiles": ["CCO", "CC(=O)O"],
                            "properties": ["homo_ev", "lumo_ev"],
                        },
                        "id": "call-7",
                    }
                ],
                50,
            ),
        ]
        budget = ContextBudget()
        for tool_calls, reference in calls:
            message = AIMessage(content="", tool_calls=tool_calls)
            assert budget.estimate_message(message) >= reference
            serialized = json.dumps(tool_calls, ensure_ascii=False, default=str)
            assert budget.estimate_text(serialized) >= reference

    def test_cjk_characters_keep_one_token_per_character(self) -> None:
        budget = ContextBudget()
        assert budget.estimate_text("碳酸乙烯酯" * 20) == 100
        assert budget.estimate_text("") == 0

    def test_estimate_is_stable_and_non_decreasing(self) -> None:
        budget = ContextBudget()
        text = "| c0 | CCO | 46.07 | -7.120 |\n| c1 | C1COC(=O)O1 | 88.06 | -7.432 |"
        assert budget.estimate_text(text) == budget.estimate_text(text)
        assert budget.estimate_text(text * 2) >= budget.estimate_text(text) * 2 - 1


class TestContextBudgetConfiguration:
    def make_settings(self, environ: dict[str, str] | None = None) -> Settings:
        base = {
            "INTERNAL_JWT_SECRET": "injected-secret",
            "ALLOW_DEV_DEFAULTS": "true",
            "LLM_PROVIDER": "scripted",
        }
        return Settings.from_env({**base, **(environ or {})})

    def test_default_config_reserves_at_least_twenty_percent_for_output(self) -> None:
        settings = self.make_settings()
        assert settings.context_window_tokens == 32000
        assert settings.llm.max_output_tokens == 8000
        assert settings.context_max_tokens == 24000
        assert settings.llm.max_output_tokens >= settings.context_window_tokens * 0.2
        assert (
            settings.context_max_tokens + settings.llm.max_output_tokens
            == settings.context_window_tokens
        )
        budget = ContextBudget()
        assert budget.window_tokens == 32000
        assert budget.output_reserve_tokens == 8000
        assert budget.max_tokens == 24000

    def test_window_input_and_output_reservation_are_configured_separately(self) -> None:
        settings = self.make_settings(
            {
                "CONTEXT_WINDOW_TOKENS": "64000",
                "LLM_MAX_OUTPUT_TOKENS": "16000",
                "CONTEXT_MAX_TOKENS": "48000",
            }
        )
        assert settings.context_window_tokens == 64000
        assert settings.llm.max_output_tokens == 16000
        assert settings.context_max_tokens == 48000
        budget = ContextBudget(
            max_tokens=settings.context_max_tokens,
            window_tokens=settings.context_window_tokens,
            output_reserve_tokens=settings.llm.max_output_tokens,
        )
        assert budget.window_tokens == 64000
        assert budget.output_reserve_tokens == 16000
        assert budget.max_tokens == 48000

    def test_unset_input_budget_is_derived_from_window_minus_output_reservation(self) -> None:
        settings = self.make_settings(
            {"CONTEXT_WINDOW_TOKENS": "64000", "LLM_MAX_OUTPUT_TOKENS": "12000"}
        )
        assert settings.context_max_tokens == 52000

    @pytest.mark.parametrize(
        ("environ", "expected"),
        [
            ({"CONTEXT_WINDOW_TOKENS": "0"}, "CONTEXT_WINDOW_TOKENS"),
            ({"CONTEXT_WINDOW_TOKENS": "-1"}, "CONTEXT_WINDOW_TOKENS"),
            ({"LLM_MAX_OUTPUT_TOKENS": "0"}, "LLM_MAX_OUTPUT_TOKENS"),
            ({"LLM_MAX_OUTPUT_TOKENS": "-1"}, "LLM_MAX_OUTPUT_TOKENS"),
            ({"CONTEXT_MAX_TOKENS": "0"}, "CONTEXT_MAX_TOKENS"),
            ({"CONTEXT_MAX_TOKENS": "-100"}, "CONTEXT_MAX_TOKENS"),
            (
                {
                    "CONTEXT_WINDOW_TOKENS": "32000",
                    "LLM_MAX_OUTPUT_TOKENS": "8000",
                    "CONTEXT_MAX_TOKENS": "25000",
                },
                "CONTEXT_WINDOW_TOKENS",
            ),
            (
                {"CONTEXT_WINDOW_TOKENS": "4096", "LLM_MAX_OUTPUT_TOKENS": "8000"},
                "CONTEXT_WINDOW_TOKENS",
            ),
            ({"CONTEXT_WINDOW_TOKENS": "abc"}, "CONTEXT_WINDOW_TOKENS"),
            ({"CONTEXT_MAX_TOKENS": "abc"}, "CONTEXT_MAX_TOKENS"),
            ({"LLM_MAX_OUTPUT_TOKENS": "abc"}, "LLM_MAX_OUTPUT_TOKENS"),
            ({"TOOL_OUTPUT_MAX_CHARS": "0"}, "TOOL_OUTPUT_MAX_CHARS"),
        ],
    )
    def test_invalid_budget_settings_fail_fast(
        self, environ: dict[str, str], expected: str
    ) -> None:
        with pytest.raises((ValueError, RuntimeError)) as exc_info:
            self.make_settings(environ)
        assert expected in str(exc_info.value)

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"max_tokens": 0},
            {"max_tokens": -1},
            {"window_tokens": 0},
            {"window_tokens": -1},
            {"output_reserve_tokens": 0},
            {"window_tokens": 1000, "max_tokens": 900, "output_reserve_tokens": 200},
            {"window_tokens": 32000, "max_tokens": 24000, "output_reserve_tokens": 0},
            {"tool_output_max_chars": 0},
        ],
    )
    def test_invalid_context_budget_construction_fails_fast(self, kwargs: dict[str, Any]) -> None:
        with pytest.raises(ValueError):
            ContextBudget(**kwargs)

    def test_max_tokens_only_construction_stays_compatible(self) -> None:
        budget = ContextBudget(max_tokens=1000, tool_output_max_chars=400)
        assert budget.max_tokens == 1000
        assert budget.window_tokens == 1000 + budget.output_reserve_tokens
        assert budget.tool_output_max_chars == 400


class TestContextBudgetMcpNamesInjection:
    def test_default_does_not_resolve_concrete_catalog_and_only_truncates_non_mcp(self) -> None:
        budget = ContextBudget(max_tokens=80000, tool_output_max_chars=200)
        text = json.dumps({"ok": True, "items": ["甲" * 20 for _ in range(30)]}, ensure_ascii=False)
        messages = [
            HumanMessage(content="查询"),
            AIMessage(
                content="",
                tool_calls=[{"name": "search_compounds", "args": {}, "id": "call-q1"}],
            ),
            ToolMessage(content=text, tool_call_id="call-q1", name="search_compounds"),
        ]

        window = budget.fit("系统提示", messages)

        sent_tool = next(m for m in window.messages if isinstance(m, ToolMessage))
        assert json.loads(sent_tool.content)["truncated"] is True
        assert budget.is_mcp_tool_name("search_compounds") is False
        assert ContextBudget(
            max_tokens=80000, mcp_tool_names=frozenset({"search_compounds"})
        ).is_mcp_tool_name("search_compounds") is True
