from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from sextans.llm.provider import (
    AnthropicChatProvider,
    ChatMessage,
    ModelEndpoint,
    ModelPurpose,
    ProviderResponseError,
    ProviderUnavailableError,
    TokenUsage,
    ToolCall,
    ToolSpec,
)


class TestAnthropic:
    def chat_endpoint(self, base_url: str, api_key: str | None = "secret") -> ModelEndpoint:
        return ModelEndpoint(
            purpose=ModelPurpose.AGENT_MAIN,
            base_url=base_url,
            model="claude-sonnet-4-5",
            api_key=api_key,
            connectivity_timeout_seconds=2.0,
        )

    def sse(self, events: list[dict[str, Any]]) -> str:
        return "".join(
            f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
        )

    async def test_anthropic_provider_streams_text_deltas(self) -> None:
        seen: list[httpx.Request] = []
        events = [
            {
                "type": "message_start",
                "message": {
                    "id": "msg_1",
                    "model": "claude-sonnet-4-5",
                    "usage": {"input_tokens": 12, "output_tokens": 1},
                },
            },
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "电解"},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "液"},
            },
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": 3},
            },
            {"type": "message_stop"},
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200, text=self.sse(events), headers={"Content-Type": "text/event-stream"}
            )

        provider = AnthropicChatProvider(transport=httpx.MockTransport(handler))
        try:
            chunks = [
                chunk
                async for chunk in provider.stream(
                    [
                        ChatMessage(role="system", content="你是助手"),
                        ChatMessage(role="user", content="你好"),
                    ],
                    self.chat_endpoint("https://anthropic.example"),
                )
            ]
        finally:
            await provider.aclose()

        assert "".join(chunk.delta for chunk in chunks) == "电解液"
        assert chunks[-1].finish_reason == "stop"
        assert chunks[-1].usage == TokenUsage(prompt_tokens=12, completion_tokens=3)
        request = seen[0]
        assert request.url.path == "/v1/messages"
        assert request.headers["x-api-key"] == "secret"
        assert request.headers["anthropic-version"] == "2023-06-01"
        payload = json.loads(request.content)
        assert payload["model"] == "claude-sonnet-4-5"
        assert payload["max_tokens"] == 4096
        assert payload["stream"] is True
        assert payload["system"] == "你是助手"
        assert payload["messages"] == [{"role": "user", "content": "你好"}]
        assert "tools" not in payload

    async def test_anthropic_provider_streams_and_merges_tool_calls(self) -> None:
        seen: list[httpx.Request] = []
        events = [
            {
                "type": "message_start",
                "message": {"id": "msg_2", "usage": {"input_tokens": 8, "output_tokens": 1}},
            },
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {
                    "type": "tool_use",
                    "id": "toolu_1",
                    "name": "search_compounds",
                    "input": {},
                },
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "input_json_delta", "partial_json": '{"query": "碳酸'},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "input_json_delta", "partial_json": '乙烯酯"}'},
            },
            {"type": "content_block_stop", "index": 0},
            {
                "type": "content_block_start",
                "index": 1,
                "content_block": {
                    "type": "tool_use",
                    "id": "toolu_2",
                    "name": "get_compound",
                    "input": {},
                },
            },
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "input_json_delta", "partial_json": '{"compound_id": "c1"}'},
            },
            {"type": "content_block_stop", "index": 1},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                "usage": {"output_tokens": 5},
            },
            {"type": "message_stop"},
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200, text=self.sse(events), headers={"Content-Type": "text/event-stream"}
            )

        tools = [
            ToolSpec(
                name="search_compounds",
                description="按关键词检索化合物库",
                parameters={
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "required": ["query"],
                },
            )
        ]
        provider = AnthropicChatProvider(transport=httpx.MockTransport(handler))
        try:
            chunks = [
                chunk
                async for chunk in provider.stream(
                    [ChatMessage(role="user", content="找化合物")],
                    self.chat_endpoint("https://anthropic.example"),
                    tools=tools,
                )
            ]
        finally:
            await provider.aclose()

        assert [chunk.tool_calls for chunk in chunks if chunk.tool_calls] == [
            (
                ToolCall(
                    id="toolu_1",
                    name="search_compounds",
                    arguments='{"query": "碳酸乙烯酯"}',
                ),
                ToolCall(id="toolu_2", name="get_compound", arguments='{"compound_id": "c1"}'),
            )
        ]
        assert "".join(chunk.delta for chunk in chunks) == ""
        assert chunks[-1].finish_reason == "tool_calls"
        assert chunks[-1].usage == TokenUsage(prompt_tokens=8, completion_tokens=5)
        payload = json.loads(seen[0].content)
        assert payload["tools"] == [
            {
                "name": "search_compounds",
                "description": "按关键词检索化合物库",
                "input_schema": tools[0].parameters,
            }
        ]

    async def test_anthropic_provider_complete_returns_text_tool_calls_and_history(self) -> None:
        seen: list[httpx.Request] = []
        reply = {
            "id": "msg_3",
            "model": "claude-sonnet-4-5",
            "content": [
                {"type": "text", "text": "已完成检索"},
                {
                    "type": "tool_use",
                    "id": "toolu_9",
                    "name": "get_compound",
                    "input": {"compound_id": "c1"},
                },
            ],
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 14, "output_tokens": 6},
        }

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json=reply)

        messages = [
            ChatMessage(role="system", content="你是助手"),
            ChatMessage(role="user", content="找成膜添加剂"),
            ChatMessage(
                role="assistant",
                content="",
                tool_calls=(
                    ToolCall(
                        id="call-1",
                        name="search_compounds",
                        arguments='{"query": "碳酸乙烯酯"}',
                    ),
                    ToolCall(
                        id="call-2",
                        name="get_compound",
                        arguments='{"compound_id": "c1"}',
                    ),
                ),
            ),
            ChatMessage(
                role="tool",
                content='{"ok": true}',
                tool_call_id="call-1",
                name="search_compounds",
            ),
            ChatMessage(
                role="tool",
                content='{"ok": true}',
                tool_call_id="call-2",
                name="get_compound",
            ),
        ]
        tools = [
            ToolSpec(
                name="get_compound",
                description="读取化合物详情",
                parameters={"type": "object", "properties": {"compound_id": {"type": "string"}}},
            )
        ]
        provider = AnthropicChatProvider(transport=httpx.MockTransport(handler))
        try:
            response = await provider.complete(
                messages, self.chat_endpoint("https://anthropic.example"), tools=tools
            )
        finally:
            await provider.aclose()

        assert response.content == "已完成检索"
        assert response.model == "claude-sonnet-4-5"
        assert response.tool_calls == (
            ToolCall(id="toolu_9", name="get_compound", arguments='{"compound_id": "c1"}'),
        )
        assert response.usage == TokenUsage(prompt_tokens=14, completion_tokens=6)
        payload = json.loads(seen[0].content)
        assert payload["stream"] is False
        assert payload["system"] == "你是助手"
        assert payload["messages"] == [
            {"role": "user", "content": "找成膜添加剂"},
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "call-1",
                        "name": "search_compounds",
                        "input": {"query": "碳酸乙烯酯"},
                    },
                    {
                        "type": "tool_use",
                        "id": "call-2",
                        "name": "get_compound",
                        "input": {"compound_id": "c1"},
                    },
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "call-1", "content": '{"ok": true}'},
                    {"type": "tool_result", "tool_use_id": "call-2", "content": '{"ok": true}'},
                ],
            },
        ]
        assert payload["tools"] == [
            {
                "name": "get_compound",
                "description": "读取化合物详情",
                "input_schema": tools[0].parameters,
            }
        ]

    async def test_anthropic_provider_maps_http_errors_malformed_and_timeouts(self) -> None:
        def http_error(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, text="upstream overloaded")

        provider = AnthropicChatProvider(transport=httpx.MockTransport(http_error))
        try:
            with pytest.raises(ProviderUnavailableError) as exc_info:
                await provider.complete(
                    [ChatMessage(role="user", content="你好")],
                    self.chat_endpoint("https://anthropic.example"),
                )
            message = str(exc_info.value)
            assert "503" in message
            assert "agent_main" in message
            assert "claude-sonnet-4-5" in message
        finally:
            await provider.aclose()

        def timeout(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("read timed out", request=request)

        timed_out = AnthropicChatProvider(transport=httpx.MockTransport(timeout))
        try:
            with pytest.raises(ProviderUnavailableError, match="unreachable"):
                await timed_out.complete(
                    [ChatMessage(role="user", content="你好")],
                    self.chat_endpoint("https://anthropic.example"),
                )
        finally:
            await timed_out.aclose()

        def malformed_body(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, text="not-json", headers={"Content-Type": "application/json"}
            )

        bad_body = AnthropicChatProvider(transport=httpx.MockTransport(malformed_body))
        try:
            with pytest.raises(ProviderResponseError, match="non-JSON"):
                await bad_body.complete(
                    [ChatMessage(role="user", content="你好")],
                    self.chat_endpoint("https://anthropic.example"),
                )
        finally:
            await bad_body.aclose()

        def malformed_stream(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                text="event: content_block_delta\ndata: not-json\n\n",
                headers={"Content-Type": "text/event-stream"},
            )

        bad_stream = AnthropicChatProvider(transport=httpx.MockTransport(malformed_stream))
        try:
            with pytest.raises(ProviderResponseError, match="malformed stream event"):
                async for _ in bad_stream.stream(
                    [ChatMessage(role="user", content="你好")],
                    self.chat_endpoint("https://anthropic.example"),
                ):
                    pass
        finally:
            await bad_stream.aclose()

        def error_event(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                text=self.sse(
                    [{"type": "error", "error": {"type": "overloaded", "message": "服务繁忙"}}]
                ),
                headers={"Content-Type": "text/event-stream"},
            )

        failed = AnthropicChatProvider(transport=httpx.MockTransport(error_event))
        try:
            with pytest.raises(ProviderResponseError, match="服务繁忙"):
                async for _ in failed.stream(
                    [ChatMessage(role="user", content="你好")],
                    self.chat_endpoint("https://anthropic.example"),
                ):
                    pass
        finally:
            await failed.aclose()

    async def test_anthropic_provider_connectivity_checks_served_model(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200,
                json={"data": [{"id": "claude-sonnet-4-5", "type": "model"}]},
            )

        provider = AnthropicChatProvider(transport=httpx.MockTransport(handler))
        try:
            await provider.check_connectivity(self.chat_endpoint("https://anthropic.example"))
            with pytest.raises(ProviderUnavailableError, match="not served"):
                await provider.check_connectivity(
                    ModelEndpoint(
                        purpose=ModelPurpose.AUTO_REVIEW,
                        base_url="https://anthropic.example",
                        model="missing-model",
                        connectivity_timeout_seconds=2.0,
                    )
                )
        finally:
            await provider.aclose()

        assert seen[0].url.path == "/v1/models"
        assert seen[0].headers["x-api-key"] == "secret"
        assert seen[0].headers["anthropic-version"] == "2023-06-01"

    async def test_anthropic_provider_observed_stream_redacts_credentials(self) -> None:
        events = [
            {
                "type": "message_start",
                "message": {
                    "id": "msg_1",
                    "usage": {"input_tokens": 4, "output_tokens": 1},
                    "provider_extension": {"request_id": "req-1"},
                },
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "结论"},
            },
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn"},
                "usage": {"output_tokens": 1},
            },
            {"type": "message_stop"},
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, text=self.sse(events), headers={"Content-Type": "text/event-stream"}
            )

        provider = AnthropicChatProvider(transport=httpx.MockTransport(handler))
        try:
            observations = [
                item
                async for item in provider.observed_stream(
                    [ChatMessage(role="user", content="查询")],
                    self.chat_endpoint("https://anthropic.example"),
                )
                if not hasattr(item, "delta")
            ]
        finally:
            await provider.aclose()

        assert [item.phase for item in observations] == [
            "request",
            "response",
            "response",
            "response",
            "response",
        ]
        assert observations[1].raw == events[0]
        assert "secret" not in json.dumps([item.raw for item in observations])
        assert observations[0].raw["model"] == "claude-sonnet-4-5"
