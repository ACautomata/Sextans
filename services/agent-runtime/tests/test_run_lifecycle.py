from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGenerationChunk
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import PrivateAttr
from runtime.app.graph import ReActGraph
from runtime.app.llm import ScriptedChatModel, ScriptedToolModel
from runtime.app.runner import RunOrchestrator
from sextans.contracts import (
    ErrorCode,
    MessageStatus,
    RunState,
    RunStatus,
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

    def of_type(self, event_type: SSEEventType) -> list[dict[str, Any]]:
        return [data for _sid, kind, data in self.events if kind == event_type]


class FailOnceModel(BaseChatModel):
    """Fails the first LLM call, then delegates to a scripted chat model."""

    failed: bool = False
    _delegate: ScriptedChatModel = PrivateAttr()

    def __init__(self) -> None:
        super().__init__()
        self._delegate = ScriptedChatModel(delay_seconds=0)

    @property
    def _llm_type(self) -> str:
        return "fail-once-scripted-fake"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        if not self.failed:
            self.failed = True
            raise RuntimeError("vllm connection reset")
        return self._delegate._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

    async def _astream(
        self, messages, stop=None, run_manager=None, **kwargs
    ) -> AsyncIterator[ChatGenerationChunk]:
        if not self.failed:
            self.failed = True
            raise RuntimeError("vllm connection reset")
        async for chunk in self._delegate._astream(
            messages, stop=stop, run_manager=run_manager, **kwargs
        ):
            yield chunk


class TestRunLifecycle:
    def make_request(self, text: str = "找成膜添加剂") -> RuntimeRunRequest:
        return RuntimeRunRequest(
            session_id=uuid4(),
            tenant_id=uuid4(),
            user_id=uuid4(),
            stage="molecule",
            message=RuntimeMessage(id=uuid4(), seq=1, content=[{"type": "text", "text": text}]),
            request_id="req-1",
            active_skills=["molecule_screening"],
        )

    async def wait_for_event(
        self, writer: FakeEventWriter, event_type: SSEEventType, timeout: float = 2.0
    ) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while not writer.of_type(event_type):
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError(f"timed out waiting for {event_type}")
            await asyncio.sleep(0.005)

    async def test_normal_run_emits_idle_status_and_completed_message(self) -> None:
        writer = FakeEventWriter()
        graph = ReActGraph(
            ScriptedChatModel(delay_seconds=0), checkpointer=InMemorySaver()
        ).compile()
        orchestrator = RunOrchestrator(graph, writer)
        request = self.make_request()

        await orchestrator.run(request, "run-1")

        statuses = writer.of_type(SSEEventType.SESSION_STATUS)
        actor = {
            "actor_kind": "main_assistant",
            "actor_id": "main",
            "actor": {"kind": "main_assistant", "id": "main"},
        }
        assert statuses == [
            {
                "tenant_id": str(request.tenant_id),
                "run_id": "run-1",
                "status": RunState.RUNNING.value,
                **actor,
            },
            {
                "tenant_id": str(request.tenant_id),
                "run_id": "run-1",
                "status": RunState.IDLE.value,
                **actor,
            },
        ]
        completed = writer.of_type(SSEEventType.MESSAGE_COMPLETED)[0]
        assert completed["status"] == MessageStatus.COMPLETED.value
        assert writer.of_type(SSEEventType.RUN_COMPLETED)[0]["status"] == RunStatus.COMPLETED.value

    async def test_completed_message_is_emitted_before_idle_status(self) -> None:
        writer = FakeEventWriter()
        graph = ReActGraph(
            ScriptedChatModel(delay_seconds=0), checkpointer=InMemorySaver()
        ).compile()
        orchestrator = RunOrchestrator(graph, writer)
        request = self.make_request()

        await orchestrator.run(request, "run-1")

        persisted = [
            kind
            for _sid, kind, _data in writer.events
            if kind in (SSEEventType.MESSAGE_COMPLETED, SSEEventType.SESSION_STATUS)
        ]
        assert persisted[-2:] == [SSEEventType.MESSAGE_COMPLETED, SSEEventType.SESSION_STATUS]
        assert writer.of_type(SSEEventType.SESSION_STATUS)[-1]["status"] == RunState.IDLE.value
        assert writer.events[-1][1] == SSEEventType.RUN_COMPLETED

    async def test_cancel_persists_partial_output_as_cancelled_message(self) -> None:
        writer = FakeEventWriter()
        model = ScriptedChatModel(delay_seconds=0.02, chunk_size=2)
        graph = ReActGraph(model, checkpointer=InMemorySaver()).compile()
        orchestrator = RunOrchestrator(graph, writer)
        request = self.make_request("请详细说明成膜添加剂的作用机理")

        task = asyncio.create_task(orchestrator.run(request, "run-1"))
        await self.wait_for_event(writer, SSEEventType.MESSAGE_DELTA)
        await asyncio.sleep(0.03)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        deltas = "".join(e["delta"] for e in writer.of_type(SSEEventType.MESSAGE_DELTA))
        assert deltas
        completed = writer.of_type(SSEEventType.MESSAGE_COMPLETED)
        assert len(completed) == 1
        assert completed[0]["status"] == MessageStatus.CANCELLED.value
        partial = completed[0]["content"][0]["text"]
        assert partial == deltas
        assert writer.of_type(SSEEventType.SESSION_STATUS)[-1]["status"] == RunState.IDLE.value
        assert writer.of_type(SSEEventType.RUN_COMPLETED)[0]["status"] == RunStatus.CANCELLED.value

    async def test_cancel_before_any_output_emits_no_message(self) -> None:
        writer = FakeEventWriter()
        model = ScriptedChatModel(delay_seconds=0.2, chunk_size=2)
        graph = ReActGraph(model, checkpointer=InMemorySaver()).compile()
        orchestrator = RunOrchestrator(graph, writer)
        request = self.make_request()

        task = asyncio.create_task(orchestrator.run(request, "run-1"))
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert writer.of_type(SSEEventType.MESSAGE_COMPLETED) == []
        assert writer.of_type(SSEEventType.SESSION_STATUS)[-1]["status"] == RunState.IDLE.value
        assert writer.of_type(SSEEventType.RUN_COMPLETED)[0]["status"] == RunStatus.CANCELLED.value

    async def test_llm_failure_emits_error_and_session_returns_to_idle_for_retry(self) -> None:
        writer = FakeEventWriter()
        graph = ReActGraph(FailOnceModel(), checkpointer=InMemorySaver()).compile()
        orchestrator = RunOrchestrator(graph, writer)
        request = self.make_request()

        await orchestrator.run(request, "run-1")

        errors = writer.of_type(SSEEventType.ERROR)
        assert len(errors) == 1
        assert errors[0]["run_id"] == "run-1"
        assert errors[0]["tenant_id"] == str(request.tenant_id)
        assert errors[0]["code"] == ErrorCode.INTERNAL.value
        assert errors[0]["message"] == "回复生成失败，请重试"
        assert writer.of_type(SSEEventType.MESSAGE_COMPLETED) == []
        assert writer.of_type(SSEEventType.SESSION_STATUS)[-1]["status"] == RunState.IDLE.value
        assert writer.of_type(SSEEventType.RUN_COMPLETED)[0]["status"] == RunStatus.ERROR.value

        await orchestrator.run(request, "run-2")
        completed = writer.of_type(SSEEventType.MESSAGE_COMPLETED)
        assert len(completed) == 1
        assert completed[0]["status"] == MessageStatus.COMPLETED.value
        assert writer.of_type(SSEEventType.RUN_COMPLETED)[-1]["status"] == RunStatus.COMPLETED.value

    async def test_whole_run_timeout_emits_timeout_error_and_idle_status(self) -> None:
        writer = FakeEventWriter()
        model = ScriptedChatModel(delay_seconds=0.05, chunk_size=1)
        graph = ReActGraph(model, checkpointer=InMemorySaver()).compile()
        orchestrator = RunOrchestrator(graph, writer, run_timeout_seconds=0.05)
        request = self.make_request("请详细说明成膜添加剂的作用机理")

        await orchestrator.run(request, "run-1")

        errors = writer.of_type(SSEEventType.ERROR)
        assert len(errors) == 1
        assert errors[0]["code"] == ErrorCode.TIMEOUT.value
        assert errors[0]["message"] == "回复生成超时，请重试"
        assert writer.of_type(SSEEventType.MESSAGE_COMPLETED) == []
        assert writer.of_type(SSEEventType.SESSION_STATUS)[-1]["status"] == RunState.IDLE.value
        assert writer.of_type(SSEEventType.RUN_COMPLETED)[0]["status"] == RunStatus.ERROR.value

    async def test_tool_timeout_returns_contract_error_and_agent_continues(self) -> None:
        async def slow_tool(args: dict) -> dict:
            await asyncio.sleep(1.0)
            return {"ok": True}

        model = ScriptedToolModel(
            turns=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {"name": "search_compounds", "args": {"query": "abc"}, "id": "call-1"}
                    ],
                ),
                AIMessage(content="该服务暂不可用，我先整理已有结果"),
            ]
        )
        writer = FakeEventWriter()
        graph = ReActGraph(
            model,
            tools={"search_compounds": slow_tool},
            checkpointer=InMemorySaver(),
            events=writer,
            tool_timeout_seconds=0.05,
        ).compile()
        orchestrator = RunOrchestrator(graph, writer)
        request = self.make_request()

        await orchestrator.run(request, "run-1")

        completed_tool = writer.of_type(SSEEventType.TOOL_CALL_COMPLETED)[0]
        assert completed_tool["status"] == "timeout"
        error = completed_tool["error"]
        assert error["code"] == "TIMEOUT"
        assert error["retryable"] is True
        assert "timeout_seconds" in error["details"]
        assert completed_tool["output"]["ok"] is False
        message = writer.of_type(SSEEventType.MESSAGE_COMPLETED)[0]
        assert message["content"][0]["text"] == "该服务暂不可用，我先整理已有结果"
        snapshot = await graph.aget_state({"configurable": {"thread_id": str(request.session_id)}})
        assert [m.type for m in snapshot.values["messages"]] == ["human", "ai", "tool", "ai"]

    async def test_tool_exception_hides_raw_error_and_logs_full_exception(self, caplog) -> None:
        secret = "db password=hunter2 internal host 10.0.0.5"

        def broken(args: dict) -> dict:
            raise RuntimeError(secret)

        model = ScriptedToolModel(
            turns=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {"name": "search_compounds", "args": {"query": "abc"}, "id": "call-1"}
                    ],
                ),
                AIMessage(content="已完成"),
            ]
        )
        writer = FakeEventWriter()
        graph = ReActGraph(
            model, tools={"search_compounds": broken}, checkpointer=InMemorySaver(), events=writer
        ).compile()
        request = self.make_request()

        with caplog.at_level(logging.ERROR, logger="runtime.app.execution.tool_calls"):
            await RunOrchestrator(graph, writer).run(request, "run-1")

        completed_tool = writer.of_type(SSEEventType.TOOL_CALL_COMPLETED)[0]
        error = completed_tool["error"]
        assert completed_tool["status"] == "error"
        assert error["code"] == "UPSTREAM_UNAVAILABLE"
        assert error["message"] == "该服务暂不可用"
        assert error["retryable"] is True
        serialized_event = json.dumps(completed_tool, ensure_ascii=False)
        assert secret not in serialized_event
        assert "RuntimeError" not in serialized_event
        assert "detail" not in error["details"]

        snapshot = await graph.aget_state({"configurable": {"thread_id": str(request.session_id)}})
        tool_message = next(m for m in snapshot.values["messages"] if m.type == "tool")
        assert secret not in tool_message.content
        assert "RuntimeError" not in tool_message.content

        failures = [
            record
            for record in caplog.records
            if record.name == "runtime.app.execution.tool_calls" and record.exc_info is not None
        ]
        assert len(failures) == 1
        failure = failures[0]
        assert secret in str(failure.exc_info)
        assert "search_compounds" in failure.getMessage()
        assert failure.tool_name == "search_compounds"
        assert failure.tool_call_id == "call-1"
        assert failure.request_id == "req-1"
        assert failure.session_id == str(request.session_id)
        assert failure.tenant_id == str(request.tenant_id)

    async def test_tool_failure_payload_follows_mcp_error_contract(self) -> None:
        def broken(args: dict) -> dict:
            raise RuntimeError("service down")

        model = ScriptedToolModel(
            turns=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {"name": "search_compounds", "args": {"query": "abc"}, "id": "call-1"}
                    ],
                ),
                AIMessage(content="已完成"),
            ]
        )
        writer = FakeEventWriter()
        graph = ReActGraph(
            model, tools={"search_compounds": broken}, checkpointer=InMemorySaver(), events=writer
        ).compile()
        request = self.make_request()
        await RunOrchestrator(graph, writer).run(request, "run-1")

        completed_tool = writer.of_type(SSEEventType.TOOL_CALL_COMPLETED)[0]
        error = completed_tool["error"]
        assert completed_tool["status"] == "error"
        assert error["code"] == "UPSTREAM_UNAVAILABLE"
        assert error["retryable"] is True
        assert error["message"] == "该服务暂不可用"
        assert isinstance(error["details"], dict)
        assert writer.of_type(SSEEventType.MESSAGE_COMPLETED)[0]["content"][0]["text"] == "已完成"

    async def test_whole_run_timeout_completes_slow_stream_when_budget_allows(self) -> None:
        writer = FakeEventWriter()
        model = ScriptedChatModel(delay_seconds=0.02, chunk_size=1)
        graph = ReActGraph(model, checkpointer=InMemorySaver()).compile()
        orchestrator = RunOrchestrator(graph, writer, run_timeout_seconds=2.0)
        request = self.make_request("简短问题")

        await orchestrator.run(request, "run-1")

        completed = writer.of_type(SSEEventType.MESSAGE_COMPLETED)
        assert len(completed) == 1
        assert completed[0]["status"] == MessageStatus.COMPLETED.value
        assert writer.of_type(SSEEventType.RUN_COMPLETED)[0]["status"] == RunStatus.COMPLETED.value
