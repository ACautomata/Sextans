from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from sextans.llm.provider import (
    ChatMessage,
    ModelEndpoint,
    ModelPurpose,
    OpenAIResponsesChatProvider,
    ProviderResponseError,
    ProviderUnavailableError,
    TokenUsage,
    ToolCall,
    ToolSpec,
)


class TestOpenAIResponses:
    def chat_endpoint(self, base_url: str, api_key: str | None = "secret") -> ModelEndpoint:
        return ModelEndpoint(
            purpose=ModelPurpose.AGENT_MAIN,
            base_url=base_url,
            model="gpt-5",
            api_key=api_key,
            connectivity_timeout_seconds=2.0,
        )

    def sse(self, events: list[dict[str, Any]]) -> str:
        return "".join(f"data: {json.dumps(event)}\n\n" for event in events)

    async def test_responses_provider_streams_text_deltas(self) -> None:
        seen: list[httpx.Request] = []
        events = [
            {"type": "response.created", "response": {"id": "resp_1", "status": "in_progress"}},
            {"type": "response.output_text.delta", "delta": "电解"},
            {"type": "response.output_text.delta", "delta": "液"},
            {"type": "response.output_text.delta", "delta": "添加剂"},
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_1",
                    "model": "gpt-5",
                    "status": "completed",
                    "usage": {"input_tokens": 7, "output_tokens": 3},
                },
            },
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200, text=self.sse(events), headers={"Content-Type": "text/event-stream"}
            )

        provider = OpenAIResponsesChatProvider(transport=httpx.MockTransport(handler))
        try:
            chunks = [
                chunk
                async for chunk in provider.stream(
                    [
                        ChatMessage(role="system", content="你是助手"),
                        ChatMessage(role="user", content="你好"),
                    ],
                    self.chat_endpoint("https://api.example/v1"),
                )
            ]
        finally:
            await provider.aclose()

        assert "".join(chunk.delta for chunk in chunks) == "电解液添加剂"
        assert chunks[-1].finish_reason == "stop"
        assert chunks[-1].usage == TokenUsage(prompt_tokens=7, completion_tokens=3)
        assert seen[0].url.path == "/v1/responses"
        assert seen[0].headers["authorization"] == "Bearer secret"
        payload = json.loads(seen[0].content)
        assert payload["model"] == "gpt-5"
        assert payload["stream"] is True
        assert payload["instructions"] == "你是助手"
        assert payload["input"] == [{"role": "user", "content": "你好"}]
        assert "tools" not in payload

    async def test_responses_provider_streams_and_merges_tool_calls(self) -> None:
        seen: list[httpx.Request] = []
        events = [
            {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {
                    "id": "fc_1",
                    "type": "function_call",
                    "call_id": "call-1",
                    "name": "search_compounds",
                    "arguments": "",
                },
            },
            {
                "type": "response.function_call_arguments.delta",
                "item_id": "fc_1",
                "output_index": 0,
                "delta": '{"query": "碳酸',
            },
            {
                "type": "response.function_call_arguments.delta",
                "item_id": "fc_1",
                "output_index": 0,
                "delta": '乙烯酯"}',
            },
            {
                "type": "response.function_call_arguments.done",
                "item_id": "fc_1",
                "output_index": 0,
                "arguments": '{"query": "碳酸乙烯酯"}',
            },
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_1",
                    "status": "completed",
                    "usage": {"input_tokens": 9, "output_tokens": 4},
                },
            },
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
        provider = OpenAIResponsesChatProvider(transport=httpx.MockTransport(handler))
        try:
            chunks = [
                chunk
                async for chunk in provider.stream(
                    [ChatMessage(role="user", content="找成膜添加剂")],
                    self.chat_endpoint("https://api.example/v1"),
                    tools=tools,
                )
            ]
        finally:
            await provider.aclose()

        assert [chunk.tool_calls for chunk in chunks if chunk.tool_calls] == [
            (
                ToolCall(
                    id="call-1",
                    name="search_compounds",
                    arguments='{"query": "碳酸乙烯酯"}',
                ),
            )
        ]
        assert "".join(chunk.delta for chunk in chunks) == ""
        assert chunks[-1].finish_reason == "tool_calls"
        payload = json.loads(seen[0].content)
        assert payload["tools"] == [
            {
                "type": "function",
                "name": "search_compounds",
                "description": "按关键词检索化合物库",
                "parameters": tools[0].parameters,
            }
        ]

    async def test_responses_provider_complete_returns_text_tool_calls_and_history(self) -> None:
        seen: list[httpx.Request] = []
        reply = {
            "id": "resp_2",
            "model": "gpt-5",
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "已完成检索"}],
                },
                {
                    "type": "function_call",
                    "id": "fc_9",
                    "call_id": "call-2",
                    "name": "get_compound",
                    "arguments": '{"compound_id": "c1"}',
                },
            ],
            "usage": {"input_tokens": 11, "output_tokens": 5},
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
                ),
            ),
            ChatMessage(
                role="tool",
                content='{"ok": true}',
                tool_call_id="call-1",
                name="search_compounds",
            ),
        ]
        provider = OpenAIResponsesChatProvider(transport=httpx.MockTransport(handler))
        try:
            response = await provider.complete(
                messages, self.chat_endpoint("https://api.example/v1")
            )
        finally:
            await provider.aclose()

        assert response.content == "已完成检索"
        assert response.model == "gpt-5"
        assert response.tool_calls == (
            ToolCall(id="call-2", name="get_compound", arguments='{"compound_id": "c1"}'),
        )
        assert response.usage == TokenUsage(prompt_tokens=11, completion_tokens=5)
        payload = json.loads(seen[0].content)
        assert payload["stream"] is False
        assert payload["instructions"] == "你是助手"
        assert payload["input"] == [
            {"role": "user", "content": "找成膜添加剂"},
            {
                "type": "function_call",
                "call_id": "call-1",
                "name": "search_compounds",
                "arguments": '{"query": "碳酸乙烯酯"}',
            },
            {
                "type": "function_call_output",
                "call_id": "call-1",
                "output": '{"ok": true}',
            },
        ]

    async def test_responses_provider_maps_http_errors_malformed_and_timeouts(self) -> None:
        def http_error(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, text="upstream overloaded")

        provider = OpenAIResponsesChatProvider(transport=httpx.MockTransport(http_error))
        try:
            with pytest.raises(ProviderUnavailableError) as exc_info:
                await provider.complete(
                    [ChatMessage(role="user", content="你好")],
                    self.chat_endpoint("https://api.example/v1"),
                )
            message = str(exc_info.value)
            assert "503" in message
            assert "agent_main" in message
            assert "gpt-5" in message

            def timeout(request: httpx.Request) -> httpx.Response:
                raise httpx.ReadTimeout("read timed out", request=request)

            timed_out = OpenAIResponsesChatProvider(transport=httpx.MockTransport(timeout))
            try:
                with pytest.raises(ProviderUnavailableError, match="unreachable"):
                    await timed_out.complete(
                        [ChatMessage(role="user", content="你好")],
                        self.chat_endpoint("https://api.example/v1"),
                    )
            finally:
                await timed_out.aclose()
        finally:
            await provider.aclose()

        def malformed_body(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, text="not-json", headers={"Content-Type": "application/json"}
            )

        bad_body = OpenAIResponsesChatProvider(transport=httpx.MockTransport(malformed_body))
        try:
            with pytest.raises(ProviderResponseError, match="non-JSON"):
                await bad_body.complete(
                    [ChatMessage(role="user", content="你好")],
                    self.chat_endpoint("https://api.example/v1"),
                )
        finally:
            await bad_body.aclose()

        def malformed_stream(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                text="data: not-json\n\n",
                headers={"Content-Type": "text/event-stream"},
            )

        bad_stream = OpenAIResponsesChatProvider(transport=httpx.MockTransport(malformed_stream))
        try:
            with pytest.raises(ProviderResponseError, match="malformed stream event"):
                async for _ in bad_stream.stream(
                    [ChatMessage(role="user", content="你好")],
                    self.chat_endpoint("https://api.example/v1"),
                ):
                    pass
        finally:
            await bad_stream.aclose()

        def failed_event(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                text=self.sse(
                    [
                        {
                            "type": "response.failed",
                            "response": {"error": {"message": "模型拒绝回答"}},
                        }
                    ]
                ),
                headers={"Content-Type": "text/event-stream"},
            )

        failed = OpenAIResponsesChatProvider(transport=httpx.MockTransport(failed_event))
        try:
            with pytest.raises(ProviderResponseError, match="模型拒绝回答"):
                async for _ in failed.stream(
                    [ChatMessage(role="user", content="你好")],
                    self.chat_endpoint("https://api.example/v1"),
                ):
                    pass
        finally:
            await failed.aclose()

    async def test_responses_provider_connectivity_checks_served_model(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"data": [{"id": "gpt-5"}, {"id": "gpt-5-mini"}]})

        provider = OpenAIResponsesChatProvider(transport=httpx.MockTransport(handler))
        try:
            await provider.check_connectivity(self.chat_endpoint("https://api.example/v1"))
            with pytest.raises(ProviderUnavailableError, match="not served"):
                await provider.check_connectivity(
                    ModelEndpoint(
                        purpose=ModelPurpose.AUTO_REVIEW,
                        base_url="https://api.example/v1",
                        model="missing-model",
                        connectivity_timeout_seconds=2.0,
                    )
                )
        finally:
            await provider.aclose()

        assert seen[0].url.path == "/v1/models"
        assert seen[0].headers["authorization"] == "Bearer secret"

    async def test_responses_provider_observed_stream_redacts_credentials(self) -> None:
        events = [
            {
                "type": "response.output_text.delta",
                "delta": "结论",
                "provider_extension": {"request_id": "resp-req-1"},
            },
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_1",
                    "status": "completed",
                    "usage": {"input_tokens": 4, "output_tokens": 1},
                },
            },
        ]

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                text=self.sse(events),
                headers={"Content-Type": "text/event-stream"},
            )

        provider = OpenAIResponsesChatProvider(transport=httpx.MockTransport(handler))
        try:
            observations = [
                item
                async for item in provider.observed_stream(
                    [ChatMessage(role="user", content="查询")],
                    self.chat_endpoint("https://api.example/v1"),
                )
                if not hasattr(item, "delta")
            ]
        finally:
            await provider.aclose()

        assert [item.phase for item in observations] == ["request", "response", "response"]
        assert observations[1].raw == events[0]
        assert "Bearer secret" not in json.dumps([item.raw for item in observations])
        assert observations[0].raw["model"] == "gpt-5"
