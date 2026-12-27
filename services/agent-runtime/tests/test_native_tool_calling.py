from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from uuid import uuid4

import httpx
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from runtime.app.graph import ReActGraph
from runtime.app.llm import LangChainChatModel, ScriptedToolModel
from runtime.app.runner import RunOrchestrator
from runtime.app.skills.catalog import ToolCatalog
from sextans.contracts import RuntimeMessage, RuntimeRunRequest, SSEEventType
from sextans.llm.provider import (
    ChatChunk,
    ChatModel,
    ChatResponse,
    LLMProvider,
    ModelEndpoint,
    ModelPurpose,
    OpenAICompatibleChatProvider,
    ProviderSettings,
    ScriptedEmbeddingProvider,
    ToolCall,
)


class FakeEventWriter:
    def __init__(self) -> None:
        self.events: list[tuple[str, SSEEventType, dict[str, Any]]] = []

    async def emit(self, session_id, event_type, data) -> str:
        self.events.append((str(session_id), event_type, data))
        return str(len(self.events))




class ToolLoopOpenAIServer:
    """Local OpenAI-compatible HTTP server scripted for one tool-calling loop."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), ToolLoopHandler)
        self._server.state = self
        self._thread = threading.Thread(
            target=lambda: self._server.serve_forever(poll_interval=0.05), daemon=True
        )

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/v1"

    def start(self) -> ToolLoopOpenAIServer:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


class ToolLoopHandler(BaseHTTPRequestHandler):
    server: ThreadingHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        return None

    @property
    def state(self) -> ToolLoopOpenAIServer:
        return self.server.state  # type: ignore[attr-defined]

    def _has_tool_result(self, body: dict[str, Any]) -> bool:
        return any(
            message.get("role") == "tool" for message in body.get("messages", [])
        )

    def _send(self, status: int, payload: Any, content_type: str) -> None:
        raw = json.dumps(payload).encode("utf-8") if content_type == "application/json" else payload
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _sse_tool_call(self) -> bytes:
        lines: list[str] = []
        fragments = ['{"query": "碳酸', '乙烯酯", "top_k": 2}']
        for position, piece in enumerate(fragments):
            delta_call: dict[str, Any] = {
                "index": 0,
                "type": "function",
                "function": {"arguments": piece},
            }
            if position == 0:
                delta_call["id"] = "call-1"
                delta_call["function"]["name"] = "search_compounds"
            chunk = {
                "choices": [
                    {"index": 0, "delta": {"tool_calls": [delta_call]}, "finish_reason": None}
                ]
            }
            lines.append(f"data: {json.dumps(chunk)}\n\n")
        final = {
            "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 3},
        }
        lines.append(f"data: {json.dumps(final)}\n\n")
        lines.append("data: [DONE]\n\n")
        return "".join(lines).encode("utf-8")

    def _sse_text(self, pieces: list[str]) -> bytes:
        lines = []
        for piece in pieces:
            chunk = {"choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}]}
            lines.append(f"data: {json.dumps(chunk)}\n\n")
        final = {
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 7, "completion_tokens": 2},
        }
        lines.append(f"data: {json.dumps(final)}\n\n")
        lines.append("data: [DONE]\n\n")
        return "".join(lines).encode("utf-8")

    def _json_reply(self, tool_turn: bool) -> dict[str, Any]:
        if tool_turn:
            message: dict[str, Any] = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {
                            "name": "search_compounds",
                            "arguments": '{"query": "碳酸乙烯酯", "top_k": 2}',
                        },
                    }
                ],
            }
            finish_reason = "tool_calls"
        else:
            message = {"role": "assistant", "content": "已检索完成"}
            finish_reason = "stop"
        return {
            "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 3},
        }

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        self.state.requests.append(body)
        tool_turn = not self._has_tool_result(body)
        if body.get("stream"):
            payload = self._sse_tool_call() if tool_turn else self._sse_text(["已检索", "完成"])
            self._send(200, payload, "text/event-stream")
            return
        self._send(200, self._json_reply(tool_turn), "application/json")


class ScriptedChatProvider:
    """Records converted messages and replays scripted provider responses."""

    def __init__(self, responses: list[ChatResponse]) -> None:
        self._responses = list(responses)
        self.requests: list[tuple[Any, ...]] = []

    async def complete(
        self,
        messages,
        endpoint: ModelEndpoint,
        tools=(),
        tool_choice=None,
    ) -> ChatResponse:
        self.requests.append(tuple(messages))
        return self._responses.pop(0)

    async def stream(
        self,
        messages,
        endpoint: ModelEndpoint,
        tools=(),
        tool_choice=None,
    ):
        response = await self.complete(messages, endpoint, tools, tool_choice)
        if response.tool_calls:
            yield ChatChunk(delta="", finish_reason="tool_calls", tool_calls=response.tool_calls)
            return
        yield ChatChunk(delta=response.content, finish_reason="stop")

    async def check_connectivity(self, endpoint: ModelEndpoint) -> None:
        return None

    async def aclose(self) -> None:
        return None


class TestNativeToolCalling:
    def make_request(self) -> RuntimeRunRequest:
        return RuntimeRunRequest(
            session_id=uuid4(),
            tenant_id=uuid4(),
            user_id=uuid4(),
            stage="molecule",
            message=RuntimeMessage(
                id=uuid4(), seq=1, content=[{"type": "text", "text": "找碳酸乙烯酯添加剂"}]
            ),
            request_id="req-tool-1",
            active_skills=["molecule_screening"],
        )

    async def test_openai_compatible_provider_tool_loop_reaches_tools_node_and_returns_result(
        self,
    ) -> None:
        server = ToolLoopOpenAIServer().start()
        invoked: list[dict[str, Any]] = []
        writer = FakeEventWriter()
        try:
            settings = ProviderSettings.from_env(
                {
                    "LLM_PROVIDER": "openai_compatible",
                    "VLLM_BASE_URL": server.base_url,
                    "MODEL_NAME": "main-model",
                }
            )
            provider = LLMProvider.from_settings(settings)

            def search(args: dict[str, Any]) -> dict[str, Any]:
                invoked.append(args)
                return {
                    "ok": True,
                    "query": args["query"],
                    "items": [{"compound_id": "c1", "name": "碳酸乙烯酯"}],
                }

            try:
                model = LangChainChatModel(provider.chat_model(ModelPurpose.AGENT_MAIN))
                graph = ReActGraph(
                    model,
                    tools={"search_compounds": search},
                    checkpointer=InMemorySaver(),
                    events=writer,
                ).compile()
                request = self.make_request()
                await RunOrchestrator(graph, writer).run(request, "run-tool-1")
            finally:
                await provider.aclose()
        finally:
            server.stop()

        assert invoked == [{"query": "碳酸乙烯酯", "top_k": 2}]
        assert len(server.requests) == 2
        assert server.requests[0]["stream"] is True

        first_tools = server.requests[0]["tools"]
        by_name = {tool["function"]["name"]: tool["function"] for tool in first_tools}
        assert by_name["search_compounds"]["parameters"] == ToolCatalog.default().schema_for(
            "search_compounds"
        )
        assert {"activate_skill", "deactivate_skill"} <= set(by_name)

        started = next(e for e in writer.events if e[1] == SSEEventType.TOOL_CALL_STARTED)
        assert started[2]["tool_call_id"] == "call-1"
        assert started[2]["tool_name"] == "search_compounds"
        assert started[2]["input"] == {"query": "碳酸乙烯酯", "top_k": 2}
        completed = next(e for e in writer.events if e[1] == SSEEventType.TOOL_CALL_COMPLETED)
        assert completed[2]["status"] == "success"
        assert completed[2]["output"]["items"][0]["compound_id"] == "c1"
        assert completed[2]["review_result"] == "allow"
        final = next(e for e in writer.events if e[1] == SSEEventType.MESSAGE_COMPLETED)
        assert final[2]["content"][0]["text"] == "已检索完成"
        deltas = "".join(
            e[2]["delta"] for e in writer.events if e[1] == SSEEventType.MESSAGE_DELTA
        )
        assert deltas == "已检索完成"

        second_messages = server.requests[1]["messages"]
        assert [m["role"] for m in second_messages] == ["system", "user", "assistant", "tool"]
        assert second_messages[2]["tool_calls"] == [
            {
                "id": "call-1",
                "type": "function",
                "function": {
                    "name": "search_compounds",
                    "arguments": '{"query": "碳酸乙烯酯", "top_k": 2}',
                },
            }
        ]
        tool_message = second_messages[3]
        assert tool_message["tool_call_id"] == "call-1"
        assert tool_message["name"] == "search_compounds"
        assert json.loads(tool_message["content"])["ok"] is True

        snapshot = await graph.aget_state(
            {"configurable": {"thread_id": str(request.session_id)}}
        )
        assert [m.type for m in snapshot.values["messages"]] == ["human", "ai", "tool", "ai"]

    async def test_langchain_chat_model_maps_tool_calls_and_tool_messages_both_ways(self) -> None:
        seen: list[dict[str, Any]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "model": "main-model",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call-9",
                                        "type": "function",
                                        "function": {
                                            "name": "get_compound",
                                            "arguments": '{"compound_id": "c-42"}',
                                        },
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                    "usage": {"prompt_tokens": 4, "completion_tokens": 2},
                },
            )

        settings = ProviderSettings.from_env(
            {
                "LLM_PROVIDER": "openai_compatible",
                "VLLM_BASE_URL": "http://vllm:8000",
                "MODEL_NAME": "main-model",
            }
        )
        provider = LLMProvider(
            settings,
            OpenAICompatibleChatProvider(transport=httpx.MockTransport(handler)),
            ScriptedEmbeddingProvider(),
        )
        try:
            model = LangChainChatModel(provider.chat_model(ModelPurpose.AGENT_MAIN))
            response = await model.ainvoke(
                [
                    HumanMessage(content="查询 c-42"),
                    AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "search_compounds",
                                "args": {"query": "碳酸乙烯酯"},
                                "id": "call-1",
                            }
                        ],
                    ),
                    ToolMessage(
                        content='{"ok": true}',
                        tool_call_id="call-1",
                        name="search_compounds",
                    ),
                ]
            )
        finally:
            await provider.aclose()

        assert response.content == ""
        assert response.tool_calls == [
            {
                "name": "get_compound",
                "args": {"compound_id": "c-42"},
                "id": "call-9",
                "type": "tool_call",
            }
        ]
        assert "tools" not in seen[0]
        assert seen[0]["messages"] == [
            {"role": "user", "content": "查询 c-42"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {
                            "name": "search_compounds",
                            "arguments": '{"query": "碳酸乙烯酯"}',
                        },
                    }
                ],
            },
            {
                "role": "tool",
                "content": '{"ok": true}',
                "name": "search_compounds",
                "tool_call_id": "call-1",
            },
        ]

    def chat_model(self, provider: ScriptedChatProvider) -> LangChainChatModel:
        endpoint = ModelEndpoint(
            purpose=ModelPurpose.AGENT_MAIN,
            base_url="http://vllm:8000/v1",
            model="main-model",
        )
        return LangChainChatModel(ChatModel(provider, endpoint))

    async def test_langchain_chat_model_generates_unique_tool_call_ids_across_turns(
        self,
    ) -> None:
        provider = ScriptedChatProvider(
            [
                ChatResponse(
                    content="",
                    model="main-model",
                    tool_calls=(
                        ToolCall(
                            id="",
                            name="search_compounds",
                            arguments='{"query": "a"}',
                        ),
                        ToolCall(
                            id="",
                            name="get_compound",
                            arguments='{"compound_id": "c1"}',
                        ),
                    ),
                ),
                ChatResponse(
                    content="",
                    model="main-model",
                    tool_calls=(
                        ToolCall(
                            id="",
                            name="search_compounds",
                            arguments='{"query": "b"}',
                        ),
                    ),
                ),
                ChatResponse(content="完成", model="main-model"),
                ChatResponse(content="完成", model="main-model"),
            ]
        )
        model = self.chat_model(provider)

        first = await model.ainvoke([HumanMessage(content="第一轮")])
        second = await model.ainvoke([HumanMessage(content="第二轮")])

        first_ids = [call["id"] for call in first.tool_calls]
        second_ids = [call["id"] for call in second.tool_calls]
        assert all(first_ids)
        assert all(second_ids)
        assert len(set([*first_ids, *second_ids])) == 3

        history = [
            HumanMessage(content="第一轮"),
            first,
            ToolMessage(content='{"ok": true}', tool_call_id=first_ids[0], name="search_compounds"),
            ToolMessage(content='{"ok": true}', tool_call_id=first_ids[1], name="get_compound"),
        ]
        await model.ainvoke(history)
        await model.ainvoke(history)

        sent_assistant_calls = [
            [(call.name, call.id) for call in message.tool_calls]
            for request in provider.requests[2:]
            for message in request
            if message.role == "assistant"
        ]
        assert sent_assistant_calls == [
            [("search_compounds", first_ids[0]), ("get_compound", first_ids[1])],
            [("search_compounds", first_ids[0]), ("get_compound", first_ids[1])],
        ]
        sent_tool_ids = [
            [message.tool_call_id for message in request if message.role == "tool"]
            for request in provider.requests[2:]
        ]
        assert sent_tool_ids == [first_ids, first_ids]

    async def test_langchain_chat_model_preserves_provider_tool_call_ids(self) -> None:
        provider = ScriptedChatProvider(
            [
                ChatResponse(
                    content="",
                    model="main-model",
                    tool_calls=(
                        ToolCall(
                            id="provider-call-42",
                            name="search_compounds",
                            arguments='{"query": "a"}',
                        ),
                    ),
                ),
                ChatResponse(content="完成", model="main-model"),
            ]
        )
        model = self.chat_model(provider)

        response = await model.ainvoke([HumanMessage(content="查询")])
        await model.ainvoke(
            [
                HumanMessage(content="查询"),
                response,
                ToolMessage(
                    content='{"ok": true}',
                    tool_call_id="provider-call-42",
                    name="search_compounds",
                ),
            ]
        )

        assert [call["id"] for call in response.tool_calls] == ["provider-call-42"]
        sent = provider.requests[-1]
        assistant = next(message for message in sent if message.role == "assistant")
        assert [call.id for call in assistant.tool_calls] == ["provider-call-42"]
        tool = next(message for message in sent if message.role == "tool")
        assert tool.tool_call_id == "provider-call-42"

    async def test_langchain_chat_model_stream_generates_unique_tool_call_ids(self) -> None:
        provider = ScriptedChatProvider(
            [
                ChatResponse(
                    content="",
                    model="main-model",
                    tool_calls=(
                        ToolCall(id="", name="search_compounds", arguments='{"query": "a"}'),
                        ToolCall(id="", name="get_compound", arguments='{"compound_id": "c1"}'),
                    ),
                ),
                ChatResponse(
                    content="",
                    model="main-model",
                    tool_calls=(
                        ToolCall(id="", name="search_compounds", arguments='{"query": "b"}'),
                    ),
                ),
            ]
        )
        model = self.chat_model(provider)

        async def streamed_ids() -> list[str]:
            combined = None
            async for chunk in model.astream([HumanMessage(content="查询")]):
                combined = chunk if combined is None else combined + chunk
            assert combined is not None
            return [call["id"] for call in combined.tool_calls]

        first_ids = await streamed_ids()
        second_ids = await streamed_ids()
        assert len(first_ids) == 2
        assert all(first_ids)
        assert all(second_ids)
        assert len(set([*first_ids, *second_ids])) == 3

    async def test_langchain_chat_model_stabilizes_ids_for_messages_missing_tool_call_ids(
        self,
    ) -> None:
        provider = ScriptedChatProvider(
            [
                ChatResponse(content="完成", model="main-model"),
                ChatResponse(content="完成", model="main-model"),
            ]
        )
        model = self.chat_model(provider)
        legacy = AIMessage(
            content="",
            tool_calls=[{"name": "search_compounds", "args": {"query": "旧"}, "id": None}],
        )
        history = [HumanMessage(content="旧消息"), legacy]

        await model.ainvoke(history)
        await model.ainvoke(history)

        sent_ids = [
            next(message for message in request if message.role == "assistant").tool_calls[0].id
            for request in provider.requests
        ]
        assert sent_ids[0]
        assert sent_ids[0] == sent_ids[1]

    async def test_scripted_tool_model_resolves_missing_tool_call_ids_uniquely(self) -> None:
        model = ScriptedToolModel(
            turns=[
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "search_compounds",
                            "args": {"query": "a"},
                            "id": None,
                        },
                        {
                            "name": "get_compound",
                            "args": {"compound_id": "c1"},
                            "id": None,
                        },
                    ],
                )
            ]
        )
        first = await model.ainvoke([HumanMessage(content="第一轮")])
        second = await model.ainvoke([HumanMessage(content="第二轮")])

        ids = [call["id"] for call in (*first.tool_calls, *second.tool_calls)]
        assert len(ids) == 4
        assert all(ids)
        assert len(set(ids)) == 4
