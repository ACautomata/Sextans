from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from typing import Any
from uuid import uuid4

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    BaseMessage,
    HumanMessage,
)
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langgraph.checkpoint.memory import InMemorySaver
from runtime.app.config import Settings
from runtime.app.graph import ReActGraph
from runtime.app.llm import ScriptedChatModel
from runtime.app.runner import RunOrchestrator
from sextans.contracts import (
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


class ToolCallingModel(BaseChatModel):
    """Calls the compound search tool once, then answers with the tool result."""

    delay_seconds: float = 0.0

    @property
    def _llm_type(self) -> str:
        return "scripted-fake"

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> ToolCallingModel:
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        if any(m.type == "tool" for m in messages):
            return ChatResult(
                generations=[ChatGeneration(message=AIMessage(content="工具结果已收到"))]
            )
        return ChatResult(
            generations=[
                ChatGeneration(
                    message=AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "search_compounds",
                                "args": {"query": "abc"},
                                "id": "call-1",
                            }
                        ],
                    )
                )
            ]
        )

    async def _astream(
        self, messages: list[BaseMessage], stop=None, run_manager=None, **kwargs
    ) -> AsyncIterator[ChatGenerationChunk]:
        if any(m.type == "tool" for m in messages):
            yield ChatGenerationChunk(message=AIMessageChunk(content="工具结果已收到"))
            return
        yield ChatGenerationChunk(
            message=AIMessageChunk(
                content="",
                tool_call_chunks=[
                    {
                        "name": "search_compounds",
                        "args": '{"query": "abc"}',
                        "id": "call-1",
                        "index": 0,
                        "type": "tool_call_chunk",
                    }
                ],
            )
        )


class DeniedToolModel(BaseChatModel):
    """Calls an unregistered tool once, then answers after the deny result."""

    delay_seconds: float = 0.0

    @property
    def _llm_type(self) -> str:
        return "scripted-fake"

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> DeniedToolModel:
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        if any(m.type == "tool" for m in messages):
            return ChatResult(
                generations=[ChatGeneration(message=AIMessage(content="已收到拒绝理由"))]
            )
        return ChatResult(
            generations=[
                ChatGeneration(
                    message=AIMessage(
                        content="",
                        tool_calls=[{"name": "forbidden", "args": {}, "id": "call-1"}],
                    )
                )
            ]
        )

    async def _astream(
        self, messages: list[BaseMessage], stop=None, run_manager=None, **kwargs
    ) -> AsyncIterator[ChatGenerationChunk]:
        if any(m.type == "tool" for m in messages):
            yield ChatGenerationChunk(message=AIMessageChunk(content="已收到拒绝理由"))
            return
        yield ChatGenerationChunk(
            message=AIMessageChunk(
                content="",
                tool_call_chunks=[
                    {
                        "name": "forbidden",
                        "args": "{}",
                        "id": "call-1",
                        "index": 0,
                        "type": "tool_call_chunk",
                    }
                ],
            )
        )


class TestRuntime:
    def make_request(
        self,
        text: str = "找适合高镍三元电解液的成膜添加剂",
        active_skills: list[str] | None = None,
    ) -> RuntimeRunRequest:
        return RuntimeRunRequest(
            session_id=uuid4(),
            tenant_id=uuid4(),
            user_id=uuid4(),
            stage="molecule",
            message=RuntimeMessage(
                id=uuid4(), seq=1, content=[{"type": "text", "text": text}]
            ),
            request_id="req-1",
            active_skills=active_skills if active_skills is not None else [],
        )

    async def test_scripted_model_streams_deterministic_reply(self) -> None:
        model = ScriptedChatModel(delay_seconds=0)
        chunks = [chunk async for chunk in model.astream([HumanMessage(content="你好")])]
        text = "".join(chunk.content for chunk in chunks)
        assert "你好" in text
        assert len(chunks) > 1

    async def test_react_graph_streams_deltas_and_persists_checkpoint(self) -> None:
        checkpointer = InMemorySaver()
        graph = ReActGraph(
            ScriptedChatModel(delay_seconds=0), checkpointer=checkpointer
        ).compile()
        writer = FakeEventWriter()
        orchestrator = RunOrchestrator(graph, writer)
        request = self.make_request("测试消息")

        await orchestrator.run(request, "run-1")

        types = [e[1] for e in writer.events]
        assert types[-3] == SSEEventType.MESSAGE_COMPLETED
        assert types[-2] == SSEEventType.SESSION_STATUS
        assert writer.events[-2][2]["status"] == "idle"
        assert types[-1] == SSEEventType.RUN_COMPLETED
        assert types.count(SSEEventType.MESSAGE_DELTA) > 1
        completed = writer.events[-3][2]
        assert completed["tenant_id"] == str(request.tenant_id)
        assert "测试消息" in completed["content"][0]["text"]
        deltas = "".join(
            e[2]["delta"] for e in writer.events if e[1] == SSEEventType.MESSAGE_DELTA
        )
        assert deltas == completed["content"][0]["text"]

        snapshot = await graph.aget_state(
            {"configurable": {"thread_id": str(request.session_id)}}
        )
        roles = [m.type for m in snapshot.values["messages"]]
        assert roles == ["human", "ai"]

    async def test_react_graph_runs_tool_loop(self) -> None:
        calls: list[dict] = []

        def search(args: dict) -> dict:
            calls.append(args)
            return {"ok": True, "query": args["query"]}

        graph = ReActGraph(
            ToolCallingModel(delay_seconds=0),
            tools={"search_compounds": search},
            checkpointer=InMemorySaver(),
        ).compile()
        writer = FakeEventWriter()
        request = self.make_request("调用工具", active_skills=["molecule_screening"])
        await RunOrchestrator(graph, writer).run(request, "run-2")

        assert calls == [{"query": "abc"}]
        completed = next(e for e in writer.events if e[1] == SSEEventType.MESSAGE_COMPLETED)
        assert completed[2]["content"][0]["text"] == "工具结果已收到"
        snapshot = await graph.aget_state(
            {"configurable": {"thread_id": str(request.session_id)}}
        )
        assert [m.type for m in snapshot.values["messages"]] == [
            "human",
            "ai",
            "tool",
            "ai",
        ]

    async def test_react_graph_denies_unregistered_tool_with_structured_reason(self) -> None:
        graph = ReActGraph(
            DeniedToolModel(delay_seconds=0), checkpointer=InMemorySaver()
        ).compile()
        writer = FakeEventWriter()
        request = self.make_request("调用未注册工具", active_skills=["molecule_screening"])
        await RunOrchestrator(graph, writer).run(request, "run-3")

        completed = next(e for e in writer.events if e[1] == SSEEventType.MESSAGE_COMPLETED)
        assert completed[2]["content"][0]["text"] == "已收到拒绝理由"
        snapshot = await graph.aget_state(
            {"configurable": {"thread_id": str(request.session_id)}}
        )
        messages = snapshot.values["messages"]
        assert [m.type for m in messages] == ["human", "ai", "tool", "ai"]
        payload = json.loads(messages[2].content)
        assert payload["decision"] == "deny"
        assert payload["tool"] == "forbidden"
        assert payload["reason"] == "该查询不在当前已启用能力允许的范围内"
        assert payload["error"]["code"] == "REVIEW_DENIED"
        assert payload["error"]["details"]["rule"] == "capability_whitelist"
        assert snapshot.values["pending_review"] is None

    def test_settings_require_secret_outside_dev(self, monkeypatch) -> None:
        monkeypatch.delenv("INTERNAL_JWT_SECRET", raising=False)
        monkeypatch.delenv("ALLOW_DEV_DEFAULTS", raising=False)
        with pytest.raises(RuntimeError):
            Settings.from_env()

    def test_react_graph_instance_attributes_stay_within_standard_limit(self) -> None:
        graph = ReActGraph(ScriptedChatModel(delay_seconds=0), checkpointer=InMemorySaver())
        assert len(vars(graph)) <= 10
