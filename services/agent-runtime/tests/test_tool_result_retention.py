from __future__ import annotations

import json
from typing import Any
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from runtime.app.archive import InMemoryArchiveRecorder
from runtime.app.config import Settings
from runtime.app.context import (
    DEFAULT_CHECKPOINT_SESSION_TOOL_RESULT_MAX_CHARS,
    DEFAULT_CHECKPOINT_TOOL_RESULT_MAX_CHARS,
    ContextBudget,
    ContextBudgetConfigError,
    ToolResultRetention,
)
from runtime.app.graph import ReActGraph
from runtime.app.llm import ScriptedToolModel
from runtime.app.operations import InMemoryOperationStore, Operation
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.catalog import ToolCatalog, ToolDefinition
from sextans.contracts import RuntimeMessage, RuntimeRunRequest, SSEEventType


class RecordingEventWriter:
    def __init__(self) -> None:
        self.events: list[tuple[str, SSEEventType, dict[str, Any]]] = []

    async def emit(self, session_id, event_type, data) -> str:
        self.events.append((str(session_id), event_type, data))
        return str(len(self.events))


class PendingOperationTool:
    async def invoke(self, args: dict[str, Any], context: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "pending": True,
            "operation_id": "operation-1",
            "correlation_id": "call-1",
        }


class RecordingTurnBuilder:
    """Records every prompt while delegating the next scripted turn to a builder."""

    def __init__(self, build: Any) -> None:
        self._build = build
        self.seen: list[list[BaseMessage]] = []

    def __call__(self, messages, index, thread_id):
        self.seen.append(list(messages))
        return self._build(messages, index, thread_id)


class TestPromptTimeToolTruncation:
    def tool_call(self, call_id: str = "call-1") -> AIMessage:
        return AIMessage(
            content="",
            tool_calls=[
                {"name": "search_compounds", "args": {"query": "大结果"}, "id": call_id}
            ],
        )

    def large_payload(self) -> dict[str, Any]:
        return {
            "ok": True,
            "items": [
                {"compound_id": f"c{index:03d}", "note": "说明" * 40} for index in range(80)
            ],
            "tail": "尾部标记-END",
        }

    def test_fit_truncates_a_prompt_copy_without_mutating_checkpoint_messages(self) -> None:
        original = json.dumps(self.large_payload(), ensure_ascii=False)
        tool_message = ToolMessage(
            content=original, tool_call_id="call-1", name="search_compounds"
        )
        messages: list[BaseMessage] = [self.tool_call(), tool_message]
        budget = ContextBudget(max_tokens=100000, tool_output_max_chars=500)

        window = budget.fit("系统提示", messages)

        assert tool_message.content == original
        sent = next(message for message in window.messages if isinstance(message, ToolMessage))
        assert sent is not tool_message
        assert len(sent.content) <= 500
        parsed = json.loads(sent.content)
        assert parsed["truncated"] is True
        assert parsed["original_chars"] == len(original)
        assert parsed["tool"] == "search_compounds"
        assert "尾部标记-END" not in sent.content

    def test_raising_the_budget_sends_more_of_the_same_tool_result(self) -> None:
        original = json.dumps(self.large_payload(), ensure_ascii=False)
        messages: list[BaseMessage] = [
            self.tool_call(),
            ToolMessage(content=original, tool_call_id="call-1", name="search_compounds"),
        ]

        small = ContextBudget(max_tokens=2000, tool_output_max_chars=300).fit(
            "系统提示", messages
        )
        large = ContextBudget(max_tokens=100000, tool_output_max_chars=20000).fit(
            "系统提示", messages
        )

        small_tool = next(message for message in small.messages if isinstance(message, ToolMessage))
        large_tool = next(message for message in large.messages if isinstance(message, ToolMessage))
        assert len(large_tool.content) > len(small_tool.content)
        assert "尾部标记-END" not in small_tool.content
        assert "尾部标记-END" in large_tool.content
        assert large_tool.content == original
        assert messages[1].content == original

    def test_prompt_preview_of_a_capped_envelope_keeps_reason_and_raw_reference(self) -> None:
        payload = {
            "ok": True,
            "items": [
                {"compound_id": f"c{index:03d}", "note": "说明" * 200} for index in range(80)
            ],
            "tail": "尾部标记-END",
        }
        full = json.dumps(payload, ensure_ascii=False)
        retention = ToolResultRetention(max_result_chars=20000, max_session_chars=30000)
        stored = retention.stored_content(
            payload, tool="search_compounds", raw_record_id="record-9"
        )
        assert len(stored) <= 20000
        messages: list[BaseMessage] = [
            self.tool_call(),
            ToolMessage(content=stored, tool_call_id="call-1", name="search_compounds"),
        ]

        window = ContextBudget(max_tokens=100000, tool_output_max_chars=2000).fit(
            "系统提示", messages
        )

        sent = next(message for message in window.messages if isinstance(message, ToolMessage))
        assert len(sent.content) <= 2000
        parsed = json.loads(sent.content)
        assert parsed["truncated"] is True
        assert parsed["reason"] == "checkpoint_result_limit"
        assert parsed["raw_record_id"] == "record-9"
        assert parsed["original_chars"] == len(full)
        assert not parsed["preview"].startswith('{"ok": true, "truncated"')

    def test_legacy_truncated_checkpoint_message_is_not_restored_by_a_larger_budget(self) -> None:
        legacy = json.dumps(
            {
                "ok": True,
                "truncated": True,
                "tool": "search_compounds",
                "original_chars": 50000,
                "preview": '{"ok": true, "items": [{"compound_id": "c000"',
            },
            ensure_ascii=False,
        )
        messages: list[BaseMessage] = [
            self.tool_call(),
            ToolMessage(content=legacy, tool_call_id="call-1", name="search_compounds"),
        ]

        window = ContextBudget(max_tokens=100000, tool_output_max_chars=12000).fit(
            "系统提示", messages
        )

        sent = next(message for message in window.messages if isinstance(message, ToolMessage))
        assert sent.content == legacy
        parsed = json.loads(sent.content)
        assert parsed["truncated"] is True
        assert parsed["original_chars"] == 50000


class TestCheckpointToolResultRetention:
    def payload(self, note: str = "说明", count: int = 40) -> dict[str, Any]:
        return {
            "ok": True,
            "items": [{"compound_id": f"c{index}", "note": note * 10} for index in range(count)],
            "tail": "尾部标记-END",
        }

    def test_within_caps_stores_the_complete_tool_result(self) -> None:
        retention = ToolResultRetention()
        payload = self.payload()

        stored = retention.stored_content(payload, tool="search_compounds")

        assert stored == json.dumps(payload, ensure_ascii=False)
        assert json.loads(stored) == payload

    def test_result_over_single_cap_stores_a_bounded_preview_with_raw_reference(self) -> None:
        retention = ToolResultRetention(max_result_chars=500, max_session_chars=2000)
        payload = self.payload()
        serialized = json.dumps(payload, ensure_ascii=False)

        stored = retention.stored_content(
            payload, tool="search_compounds", raw_record_id="record-1"
        )

        assert len(stored) <= 500
        assert "尾部标记-END" not in stored
        parsed = json.loads(stored)
        assert parsed["ok"] is True
        assert parsed["truncated"] is True
        assert parsed["reason"] == "checkpoint_result_limit"
        assert parsed["tool"] == "search_compounds"
        assert parsed["original_chars"] == len(serialized)
        assert parsed["raw_record_id"] == "record-1"
        assert serialized.startswith(parsed["preview"].removesuffix("…（已截断）"))

    def test_session_cap_bounds_later_results_to_the_remaining_budget(self) -> None:
        retention = ToolResultRetention(max_result_chars=600, max_session_chars=1000)
        first_payload = {"ok": True, "data": "a" * 560}
        second_payload = {"ok": True, "data": "b" * 560}
        first = retention.stored_content(first_payload, tool="search_compounds")
        used = retention.used_chars([ToolMessage(content=first, tool_call_id="call-1")])
        assert json.loads(first) == first_payload

        second = retention.stored_content(
            second_payload, tool="search_compounds", session_used_chars=used
        )

        assert len(second) <= 1000 - len(first)
        parsed = json.loads(second)
        assert parsed["truncated"] is True
        assert parsed["reason"] == "checkpoint_session_limit"
        assert parsed["original_chars"] == len(json.dumps(second_payload, ensure_ascii=False))

    def test_exhausted_session_cap_keeps_only_metadata_preview(self) -> None:
        retention = ToolResultRetention(max_result_chars=400, max_session_chars=400)
        payload = {"ok": True, "data": "c" * 500}

        stored = retention.stored_content(
            payload, tool="search_compounds", session_used_chars=400
        )

        parsed = json.loads(stored)
        assert parsed["truncated"] is True
        assert parsed["reason"] == "checkpoint_session_limit"
        assert parsed["preview"] == ""
        assert parsed["original_chars"] == len(json.dumps(payload, ensure_ascii=False))

    def test_used_chars_counts_only_tool_messages(self) -> None:
        retention = ToolResultRetention()
        messages = [
            HumanMessage(content="用户问题" * 10),
            AIMessage(content="回答" * 10),
            ToolMessage(content="工具结果" * 5, tool_call_id="call-1"),
            ToolMessage(content="第二结果" * 3, tool_call_id="call-2"),
        ]

        assert retention.used_chars(messages) == len("工具结果" * 5) + len("第二结果" * 3)

    @pytest.mark.parametrize(
        ("max_result_chars", "max_session_chars", "expected"),
        [
            (0, 1000, "TOOL_RESULT_CHECKPOINT_MAX_CHARS"),
            (-1, 1000, "TOOL_RESULT_CHECKPOINT_MAX_CHARS"),
            (500, 0, "TOOL_RESULT_SESSION_MAX_CHARS"),
            (500, -1, "TOOL_RESULT_SESSION_MAX_CHARS"),
            (1000, 500, "TOOL_RESULT_SESSION_MAX_CHARS"),
        ],
    )
    def test_invalid_caps_fail_fast(
        self, max_result_chars: int, max_session_chars: int, expected: str
    ) -> None:
        with pytest.raises(ContextBudgetConfigError) as exc_info:
            ToolResultRetention(
                max_result_chars=max_result_chars, max_session_chars=max_session_chars
            )
        assert expected in str(exc_info.value)

    def test_default_caps_cover_representative_large_outputs(self) -> None:
        assert DEFAULT_CHECKPOINT_TOOL_RESULT_MAX_CHARS == 64000
        assert DEFAULT_CHECKPOINT_SESSION_TOOL_RESULT_MAX_CHARS == 256000
        retention = ToolResultRetention()
        assert retention.max_result_chars == DEFAULT_CHECKPOINT_TOOL_RESULT_MAX_CHARS
        assert retention.max_session_chars == DEFAULT_CHECKPOINT_SESSION_TOOL_RESULT_MAX_CHARS

        typical = {
            "ok": True,
            "results": [
                {"document_id": f"doc-{index}", "excerpt": "成膜机理说明" * 150}
                for index in range(10)
            ],
        }
        typical_stored = retention.stored_content(typical, tool="search_knowledge")
        assert json.loads(typical_stored) == typical

        oversized = {
            "ok": True,
            "items": [
                {"compound_id": f"cmp-{index:04d}", "note": "说明" * 100}
                for index in range(4200)
            ],
        }
        stored = retention.stored_content(oversized, tool="search_compounds")
        assert len(stored) <= DEFAULT_CHECKPOINT_TOOL_RESULT_MAX_CHARS
        parsed = json.loads(stored)
        assert parsed["truncated"] is True
        assert parsed["reason"] == "checkpoint_result_limit"
        assert parsed["original_chars"] > 1000000


class TestToolResultRetentionConfiguration:
    def make_settings(self, environ: dict[str, str] | None = None) -> Settings:
        base = {
            "INTERNAL_JWT_SECRET": "injected-secret",
            "ALLOW_DEV_DEFAULTS": "true",
            "LLM_PROVIDER": "scripted",
        }
        return Settings.from_env({**base, **(environ or {})})

    def test_settings_expose_checkpoint_retention_caps_from_env(self) -> None:
        settings = self.make_settings(
            {
                "TOOL_RESULT_CHECKPOINT_MAX_CHARS": "50000",
                "TOOL_RESULT_SESSION_MAX_CHARS": "200000",
            }
        )
        assert settings.tool_result_checkpoint_max_chars == 50000
        assert settings.tool_result_session_max_chars == 200000

    def test_default_settings_use_documented_retention_caps(self) -> None:
        settings = self.make_settings()
        assert settings.tool_result_checkpoint_max_chars == 64000
        assert settings.tool_result_session_max_chars == 256000

    @pytest.mark.parametrize(
        "environ",
        [
            {"TOOL_RESULT_CHECKPOINT_MAX_CHARS": "0"},
            {"TOOL_RESULT_CHECKPOINT_MAX_CHARS": "abc"},
            {"TOOL_RESULT_SESSION_MAX_CHARS": "0"},
            {
                "TOOL_RESULT_CHECKPOINT_MAX_CHARS": "5000",
                "TOOL_RESULT_SESSION_MAX_CHARS": "4000",
            },
        ],
    )
    def test_invalid_retention_settings_fail_fast(self, environ: dict[str, str]) -> None:
        with pytest.raises(ContextBudgetConfigError):
            self.make_settings(environ)


class TestGraphToolResultRetention:
    def make_request(
        self, text: str = "读取完整实验数据", session_id=None
    ) -> RuntimeRunRequest:
        return RuntimeRunRequest(
            session_id=session_id or uuid4(),
            tenant_id=uuid4(),
            user_id=uuid4(),
            stage="molecule",
            message=RuntimeMessage(id=uuid4(), seq=1, content=[{"type": "text", "text": text}]),
            request_id="req-retention",
            active_skills=["molecule_screening"],
        )

    @staticmethod
    def tool_call_then_reply(messages, _index, _thread_id):
        if any(isinstance(message, ToolMessage) for message in messages):
            return AIMessage(content="已读取")
        return AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "search_compounds",
                    "args": {"query": "全部记录"},
                    "id": "call-large",
                }
            ],
        )

    @staticmethod
    def final_reply(_messages, _index, _thread_id):
        return AIMessage(content="再次整理完成")

    @staticmethod
    def compute_call_then_reply(messages, _index, _thread_id):
        if any(isinstance(message, ToolMessage) for message in messages):
            return AIMessage(content="异步结果已读取")
        return AIMessage(
            content="",
            tool_calls=[
                {"name": "compute_properties", "args": {}, "id": "call-1"}
            ],
        )

    async def test_graph_keeps_complete_tool_result_in_checkpoint_and_truncates_prompt(
        self,
    ) -> None:
        payload = {
            "ok": True,
            "report": "原始结果-" + ("完整数据" * 2000) + "-尾部标记-END",
        }
        full = json.dumps(payload, ensure_ascii=False)
        writer = RecordingEventWriter()
        recorder = RecordingTurnBuilder(self.tool_call_then_reply)
        model = ScriptedToolModel(turn_builder=recorder)
        graph = ReActGraph(
            model,
            tools={"search_compounds": lambda args: payload},
            checkpointer=InMemorySaver(),
            events=writer,
            context_budget=ContextBudget(max_tokens=80000, tool_output_max_chars=600),
        ).compile()
        request = self.make_request()

        await RunOrchestrator(graph, writer).run(request, "run-retention")

        snapshot = await graph.aget_state(
            {"configurable": {"thread_id": str(request.session_id)}}
        )
        stored = next(
            message
            for message in snapshot.values["messages"]
            if isinstance(message, ToolMessage)
        )
        assert stored.content == full
        prompt_tool = next(
            message
            for message in recorder.seen[-1]
            if isinstance(message, ToolMessage)
        )
        assert len(prompt_tool.content) <= 600
        parsed = json.loads(prompt_tool.content)
        assert parsed["truncated"] is True
        assert parsed["original_chars"] == len(full)
        assert "尾部标记-END" not in prompt_tool.content

    async def test_resumed_session_with_a_larger_budget_uses_more_original_content(self) -> None:
        payload = {
            "ok": True,
            "report": "原始结果-" + ("完整数据" * 2000) + "-尾部标记-END",
        }
        full = json.dumps(payload, ensure_ascii=False)
        checkpointer = InMemorySaver()
        writer = RecordingEventWriter()
        first_recorder = RecordingTurnBuilder(self.tool_call_then_reply)
        first_model = ScriptedToolModel(turn_builder=first_recorder)
        first_graph = ReActGraph(
            first_model,
            tools={"search_compounds": lambda args: payload},
            checkpointer=checkpointer,
            events=writer,
            context_budget=ContextBudget(max_tokens=2000, tool_output_max_chars=300),
        ).compile()
        session_id = uuid4()
        first = self.make_request("读取完整实验数据", session_id=session_id)
        await RunOrchestrator(first_graph, writer).run(first, "run-small-budget")
        first_tool = next(
            message for message in first_recorder.seen[1] if isinstance(message, ToolMessage)
        )
        second_recorder = RecordingTurnBuilder(self.final_reply)
        second_model = ScriptedToolModel(turn_builder=second_recorder)
        second_graph = ReActGraph(
            second_model,
            tools={"search_compounds": lambda args: payload},
            checkpointer=checkpointer,
            events=writer,
            context_budget=ContextBudget(max_tokens=80000, tool_output_max_chars=20000),
        ).compile()
        second = first.model_copy(
            update={
                "message": RuntimeMessage(
                    id=uuid4(), seq=2, content=[{"type": "text", "text": "请使用完整结果"}]
                ),
                "request_id": "req-retention-2",
            }
        )
        await RunOrchestrator(second_graph, writer).run(second, "run-large-budget")

        snapshot = await first_graph.aget_state(
            {"configurable": {"thread_id": str(session_id)}}
        )
        stored = next(
            message
            for message in snapshot.values["messages"]
            if isinstance(message, ToolMessage)
        )
        assert stored.content == full
        small_tool = first_tool
        large_tool = next(
            message for message in second_recorder.seen[0] if isinstance(message, ToolMessage)
        )
        assert len(small_tool.content) < len(large_tool.content)
        assert "尾部标记-END" not in small_tool.content
        assert "尾部标记-END" in large_tool.content
        assert large_tool.content == full

    async def test_over_checkpoint_cap_stores_envelope_while_archive_and_sse_keep_full(
        self,
    ) -> None:
        payload = {
            "ok": True,
            "report": "原始结果-" + ("完整数据" * 500) + "-尾部标记-END",
        }
        writer = RecordingEventWriter()
        archive = InMemoryArchiveRecorder()
        recorder = RecordingTurnBuilder(self.tool_call_then_reply)
        model = ScriptedToolModel(turn_builder=recorder)
        graph = ReActGraph(
            model,
            tools={"search_compounds": lambda args: payload},
            checkpointer=InMemorySaver(),
            events=writer,
            archive=archive,
            context_budget=ContextBudget(max_tokens=80000, tool_output_max_chars=12000),
            tool_result_retention=ToolResultRetention(
                max_result_chars=500, max_session_chars=2000
            ),
        ).compile()
        request = self.make_request()

        await RunOrchestrator(graph, writer, archive=archive).run(request, "run-capped")

        snapshot = await graph.aget_state(
            {"configurable": {"thread_id": str(request.session_id)}}
        )
        stored = next(
            message
            for message in snapshot.values["messages"]
            if isinstance(message, ToolMessage)
        )
        assert len(stored.content) <= 500
        parsed = json.loads(stored.content)
        assert parsed["truncated"] is True
        assert parsed["reason"] == "checkpoint_result_limit"
        assert "尾部标记-END" not in stored.content
        prompt_tool = next(
            message for message in recorder.seen[-1] if isinstance(message, ToolMessage)
        )
        assert json.loads(prompt_tool.content)["truncated"] is True

        records = await archive.list_records(request.session_id)
        archived = next(record for record in records if record.kind == "tool.result")
        assert archived.payload["output"] == payload
        assert parsed["raw_record_id"] == str(archived.id)
        completed = next(
            event for event in writer.events if event[1] == SSEEventType.TOOL_CALL_COMPLETED
        )
        assert completed[2]["output"] == payload

    async def test_session_cap_applies_across_sequential_tool_results(self) -> None:
        payloads = {
            "first-call": {"ok": True, "data": "a" * 560},
            "second-call": {"ok": True, "data": "b" * 560},
        }
        seen: list[list[BaseMessage]] = []

        def build_turn(messages, _index, _thread_id):
            seen.append(list(messages))
            tool_ids = {
                message.tool_call_id
                for message in messages
                if isinstance(message, ToolMessage)
            }
            if "first-call" not in tool_ids:
                return AIMessage(
                    content="",
                    tool_calls=[
                        {"name": "search_compounds", "args": {"query": "一"}, "id": "first-call"}
                    ],
                )
            if "second-call" not in tool_ids:
                return AIMessage(
                    content="",
                    tool_calls=[
                        {"name": "search_compounds", "args": {"query": "二"}, "id": "second-call"}
                    ],
                )
            return AIMessage(content="完成")

        def search(args: dict[str, Any]) -> dict[str, Any]:
            return payloads["first-call"] if args["query"] == "一" else payloads["second-call"]

        writer = RecordingEventWriter()
        graph = ReActGraph(
            ScriptedToolModel(turn_builder=build_turn),
            tools={"search_compounds": search},
            checkpointer=InMemorySaver(),
            events=writer,
            context_budget=ContextBudget(max_tokens=80000, tool_output_max_chars=12000),
            tool_result_retention=ToolResultRetention(
                max_result_chars=600, max_session_chars=1000
            ),
        ).compile()
        request = self.make_request()

        await RunOrchestrator(graph, writer).run(request, "run-session-cap")

        snapshot = await graph.aget_state(
            {"configurable": {"thread_id": str(request.session_id)}}
        )
        tools = [
            message
            for message in snapshot.values["messages"]
            if isinstance(message, ToolMessage)
        ]
        assert len(tools) == 2
        first = json.loads(tools[0].content)
        second = json.loads(tools[1].content)
        assert first == payloads["first-call"]
        assert second["truncated"] is True
        assert second["reason"] == "checkpoint_session_limit"
        assert len(tools[0].content) + len(tools[1].content) <= 1000

    async def test_async_operation_completion_uses_checkpoint_caps_and_full_sse_output(
        self,
    ) -> None:
        payload = {"ok": True, "value": "完整数据" * 500 + "-尾部标记-END"}
        full = json.dumps(payload, ensure_ascii=False)
        recorder = RecordingTurnBuilder(self.compute_call_then_reply)
        writer = RecordingEventWriter()
        operations = InMemoryOperationStore()
        retention = ToolResultRetention(max_result_chars=500, max_session_chars=2000)
        graph = ReActGraph(
            ScriptedToolModel(turn_builder=recorder),
            tools={"compute_properties": PendingOperationTool()},
            checkpointer=InMemorySaver(),
            events=writer,
            operations=operations,
            catalog=ToolCatalog(
                [ToolDefinition("compute_properties", "properties", {"type": "object"})]
            ),
            context_budget=ContextBudget(max_tokens=80000, tool_output_max_chars=300),
            tool_result_retention=retention,
        ).compile()
        orchestrator = RunOrchestrator(
            graph, writer, operations=operations, tool_result_retention=retention
        )
        request = self.make_request("异步核验")
        await orchestrator.run(request, "run-async")

        completed = Operation(
            operation_id="operation-1",
            session_id=request.session_id,
            tool_call_id="call-1",
            tool_name="compute_properties",
            correlation_id="call-1",
            idempotency_key="call-1",
            status="completed",
            output=payload,
        )
        assert await orchestrator.complete_operation(request.session_id, completed) is True

        snapshot = await graph.aget_state(
            {"configurable": {"thread_id": str(request.session_id)}}
        )
        stored = next(
            message for message in snapshot.values["messages"] if isinstance(message, ToolMessage)
        )
        assert len(stored.content) <= 500
        parsed_stored = json.loads(stored.content)
        assert parsed_stored["truncated"] is True
        assert parsed_stored["reason"] == "checkpoint_result_limit"
        assert "尾部标记-END" not in stored.content
        prompt_tool = next(
            message for message in recorder.seen[-1] if isinstance(message, ToolMessage)
        )
        assert len(prompt_tool.content) <= 300
        parsed_prompt = json.loads(prompt_tool.content)
        assert parsed_prompt["truncated"] is True
        assert parsed_prompt["original_chars"] == len(full)
        event = next(
            event for event in writer.events if event[1] == SSEEventType.OPERATION_COMPLETED
        )
        assert event[2]["output"] == payload
