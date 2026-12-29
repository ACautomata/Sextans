from __future__ import annotations

import httpx
import pytest
from fake_openai_server import ScriptedOpenAIServer
from sextans.llm.provider import (
    ChatMessage,
    ModelEndpoint,
    ModelPurpose,
    OpenAICompatibleChatProvider,
    OpenAICompatibleEmbeddingProvider,
    ProviderResponseError,
    ProviderUnavailableError,
    ToolCall,
    ToolChoice,
    ToolSpec,
)
from sextans.llm.provider.openai_compatible import ToolCallAccumulator, ToolCallFragment

SEARCH_TOOLS = [
    ToolSpec(
        name="search_compounds",
        description="按关键词检索化合物库",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "minLength": 1},
                "top_k": {"type": "integer", "minimum": 1, "maximum": 100},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    )
]

SEARCH_TOOL_CALLS = [
    {
        "id": "call-1",
        "type": "function",
        "function": {
            "name": "search_compounds",
            "arguments": '{"query": "碳酸乙烯酯", "top_k": 2}',
        },
    }
]

SEARCH_TOOL_CALL = ToolCall(
    id="call-1",
    name="search_compounds",
    arguments='{"query": "碳酸乙烯酯", "top_k": 2}',
)

SEARCH_TOOL_PAYLOAD = [
    {
        "type": "function",
        "function": {
            "name": "search_compounds",
            "description": "按关键词检索化合物库",
            "parameters": SEARCH_TOOLS[0].parameters,
        },
    }
]


class TestOpenaiCompatible:
    def chat_endpoint(self, base_url: str, api_key: str | None = "secret") -> ModelEndpoint:
        return ModelEndpoint(
            purpose=ModelPurpose.AGENT_MAIN,
            base_url=base_url,
            model="Qwen/Qwen2.5-72B-Instruct",
            api_key=api_key,
            connectivity_timeout_seconds=2.0,
        )

    def embedding_endpoint(self, base_url: str, api_key: str | None = "secret") -> ModelEndpoint:
        return ModelEndpoint(
            purpose=ModelPurpose.EMBEDDING,
            base_url=base_url,
            model="bge-m3",
            api_key=api_key,
            connectivity_timeout_seconds=2.0,
        )

    async def test_openai_chat_provider_streams_sse_deltas(self, 
        openai_server: ScriptedOpenAIServer,
    ) -> None:
        openai_server.chat_chunks = ["电解", "液", "添加剂"]
        provider = OpenAICompatibleChatProvider()
        messages = [
            ChatMessage(role="system", content="你是助手"),
            ChatMessage(role="user", content="你好"),
        ]
        try:
            chunks = [
                chunk
                async for chunk in provider.stream(
                    messages, self.chat_endpoint(openai_server.base_url)
                )
            ]
        finally:
            await provider.aclose()

        assert "".join(chunk.delta for chunk in chunks) == "电解液添加剂"
        assert chunks[-1].finish_reason == "stop"
        assert chunks[-1].usage is not None
        assert chunks[-1].usage.completion_tokens == 2

        request = openai_server.requests[-1]
        assert request.path == "/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer secret"
        assert request.body["model"] == "Qwen/Qwen2.5-72B-Instruct"
        assert request.body["stream"] is True
        assert request.body["stream_options"] == {"include_usage": True}
        assert request.body["messages"] == [
            {"role": "system", "content": "你是助手"},
            {"role": "user", "content": "你好"},
        ]

    async def test_openai_chat_provider_omits_authorization_without_api_key(self, 
        openai_server: ScriptedOpenAIServer,
    ) -> None:
        provider = OpenAICompatibleChatProvider()
        try:
            await provider.complete(
                [ChatMessage(role="user", content="你好")],
                self.chat_endpoint(openai_server.base_url, api_key=None),
            )
        finally:
            await provider.aclose()
        assert "authorization" not in openai_server.requests[-1].headers

    async def test_openai_chat_provider_complete_returns_content_and_usage(self, 
        openai_server: ScriptedOpenAIServer,
    ) -> None:
        openai_server.chat_reply = "完整回复"
        provider = OpenAICompatibleChatProvider()
        try:
            response = await provider.complete(
                [ChatMessage(role="user", content="你好")],
                self.chat_endpoint(openai_server.base_url),
            )
        finally:
            await provider.aclose()

        assert response.content == "完整回复"
        assert response.model == "Qwen/Qwen2.5-72B-Instruct"
        assert response.usage is not None
        assert response.usage.prompt_tokens == 3
        assert openai_server.requests[-1].body["stream"] is False

    async def test_openai_chat_provider_connectivity_checks_served_model(self, 
        openai_server: ScriptedOpenAIServer,
    ) -> None:
        provider = OpenAICompatibleChatProvider()
        try:
            await provider.check_connectivity(self.chat_endpoint(openai_server.base_url))
            with pytest.raises(ProviderUnavailableError, match="not served"):
                await provider.check_connectivity(
                    ModelEndpoint(
                        purpose=ModelPurpose.AUTO_REVIEW,
                        base_url=openai_server.base_url,
                        model="missing-model",
                        connectivity_timeout_seconds=2.0,
                    )
                )
        finally:
            await provider.aclose()

    async def test_openai_chat_provider_reports_unreachable_endpoint_clearly(self) -> None:
        provider = OpenAICompatibleChatProvider()
        endpoint = ModelEndpoint(
            purpose=ModelPurpose.AGENT_MAIN,
            base_url="http://127.0.0.1:1/v1",
            model="main-model",
            connectivity_timeout_seconds=1.0,
        )
        try:
            with pytest.raises(ProviderUnavailableError) as exc_info:
                await provider.check_connectivity(endpoint)
        finally:
            await provider.aclose()
        message = str(exc_info.value)
        assert "agent_main" in message
        assert "main-model" in message
        assert "http://127.0.0.1:1/v1" in message

    async def test_openai_chat_provider_raises_on_http_error(self, 
        openai_server: ScriptedOpenAIServer,
    ) -> None:
        openai_server.error_status = 503
        provider = OpenAICompatibleChatProvider()
        try:
            with pytest.raises(ProviderUnavailableError, match="503"):
                await provider.complete(
                    [ChatMessage(role="user", content="你好")],
                    self.chat_endpoint(openai_server.base_url),
                )
        finally:
            await provider.aclose()

    async def test_openai_chat_provider_raises_on_malformed_response(self, 
        openai_server: ScriptedOpenAIServer,
    ) -> None:
        openai_server.malformed_chat_body = True
        provider = OpenAICompatibleChatProvider()
        try:
            with pytest.raises(ProviderResponseError):
                await provider.complete(
                    [ChatMessage(role="user", content="你好")],
                    self.chat_endpoint(openai_server.base_url),
                )
        finally:
            await provider.aclose()

    async def test_openai_embedding_provider_posts_to_v1_embeddings(self, 
        openai_server: ScriptedOpenAIServer,
    ) -> None:
        openai_server.embedding_dimension = 3
        provider = OpenAICompatibleEmbeddingProvider()
        try:
            response = await provider.embed(
                ["电解液", "正极材料"],
                self.embedding_endpoint(openai_server.root_url, api_key=None),
            )
        finally:
            await provider.aclose()

        assert len(response.vectors) == 2
        assert response.vectors[0] == (1.0, 1.1, 1.2)
        assert response.vectors[1] == (2.0, 2.1, 2.2)
        assert response.model == "bge-m3"
        assert response.prompt_tokens == 2

        request = openai_server.requests[-1]
        assert request.path == "/v1/embeddings"
        assert request.body == {"model": "bge-m3", "input": ["电解液", "正极材料"]}
        assert "authorization" not in request.headers

    async def test_openai_embedding_provider_connectivity_calls_embeddings(self, 
        openai_server: ScriptedOpenAIServer,
    ) -> None:
        provider = OpenAICompatibleEmbeddingProvider()
        try:
            await provider.check_connectivity(self.embedding_endpoint(openai_server.base_url))
            assert openai_server.requests[-1].path == "/v1/embeddings"
            openai_server.error_status = 404
            with pytest.raises(ProviderUnavailableError, match="embedding"):
                await provider.check_connectivity(self.embedding_endpoint(openai_server.base_url))
        finally:
            await provider.aclose()

    async def test_openai_embedding_provider_rejects_mismatched_vector_count(self, 
        openai_server: ScriptedOpenAIServer,
    ) -> None:
        openai_server.embedding_count_override = 1
        provider = OpenAICompatibleEmbeddingProvider()
        try:
            with pytest.raises(ProviderResponseError, match="expected 2 embeddings"):
                await provider.embed(
                    ["a", "b"], self.embedding_endpoint(openai_server.base_url)
                )
        finally:
            await provider.aclose()

    async def test_openai_embedding_provider_handles_empty_input(self, 
        openai_server: ScriptedOpenAIServer,
    ) -> None:
        provider = OpenAICompatibleEmbeddingProvider()
        try:
            response = await provider.embed([], self.embedding_endpoint(openai_server.base_url))
        finally:
            await provider.aclose()
        assert response.vectors == ()
        assert openai_server.requests == []

    async def test_openai_chat_provider_complete_sends_tools_and_parses_tool_calls(self, 
        openai_server: ScriptedOpenAIServer,
    ) -> None:
        openai_server.chat_tool_calls = SEARCH_TOOL_CALLS
        openai_server.chat_reply = ""
        provider = OpenAICompatibleChatProvider()
        try:
            response = await provider.complete(
                [ChatMessage(role="user", content="找成膜添加剂")],
                self.chat_endpoint(openai_server.base_url),
                tools=SEARCH_TOOLS,
            )
        finally:
            await provider.aclose()

        assert response.content == ""
        assert response.tool_calls == (SEARCH_TOOL_CALL,)
        body = openai_server.requests[-1].body
        assert body["tools"] == SEARCH_TOOL_PAYLOAD

    @pytest.mark.parametrize(
        ("raw_choice", "expected_payload"),
        [
            ("auto", "auto"),
            ("none", "none"),
            ("required", "required"),
            (
                "search_compounds",
                {"type": "function", "function": {"name": "search_compounds"}},
            ),
        ],
    )
    async def test_openai_chat_provider_complete_sends_supported_tool_choice(
        self,
        openai_server: ScriptedOpenAIServer,
        raw_choice,
        expected_payload,
    ) -> None:
        provider = OpenAICompatibleChatProvider()
        try:
            await provider.complete(
                [ChatMessage(role="user", content="找成膜添加剂")],
                self.chat_endpoint(openai_server.base_url),
                tools=SEARCH_TOOLS,
                tool_choice=ToolChoice.from_value(raw_choice),
            )
        finally:
            await provider.aclose()

        body = openai_server.requests[-1].body
        assert body["tools"] == SEARCH_TOOL_PAYLOAD
        assert body["tool_choice"] == expected_payload

    @pytest.mark.parametrize(
        ("raw_choice", "expected_payload"),
        [
            ("auto", "auto"),
            ("none", "none"),
            ("required", "required"),
            (
                "search_compounds",
                {"type": "function", "function": {"name": "search_compounds"}},
            ),
        ],
    )
    async def test_openai_chat_provider_stream_sends_supported_tool_choice(
        self,
        openai_server: ScriptedOpenAIServer,
        raw_choice,
        expected_payload,
    ) -> None:
        provider = OpenAICompatibleChatProvider()
        try:
            chunks = [
                chunk
                async for chunk in provider.stream(
                    [ChatMessage(role="user", content="找成膜添加剂")],
                    self.chat_endpoint(openai_server.base_url),
                    tools=SEARCH_TOOLS,
                    tool_choice=ToolChoice.from_value(raw_choice),
                )
            ]
        finally:
            await provider.aclose()

        assert chunks
        body = openai_server.requests[-1].body
        assert body["tools"] == SEARCH_TOOL_PAYLOAD
        assert body["tool_choice"] == expected_payload

    async def test_openai_chat_provider_omits_tool_choice_when_unset(
        self,
        openai_server: ScriptedOpenAIServer,
    ) -> None:
        provider = OpenAICompatibleChatProvider()
        try:
            await provider.complete(
                [ChatMessage(role="user", content="找成膜添加剂")],
                self.chat_endpoint(openai_server.base_url),
                tools=SEARCH_TOOLS,
            )
        finally:
            await provider.aclose()

        assert "tool_choice" not in openai_server.requests[-1].body

    async def test_openai_chat_provider_rejects_unknown_named_tool_choice_before_request(
        self,
        openai_server: ScriptedOpenAIServer,
    ) -> None:
        provider = OpenAICompatibleChatProvider()
        try:
            with pytest.raises(ValueError, match="missing_tool"):
                await provider.complete(
                    [ChatMessage(role="user", content="找成膜添加剂")],
                    self.chat_endpoint(openai_server.base_url),
                    tools=SEARCH_TOOLS,
                    tool_choice=ToolChoice.from_value("missing_tool"),
                )
        finally:
            await provider.aclose()

        assert openai_server.requests == []

    async def test_openai_chat_provider_rejects_tool_choice_without_offered_tools(
        self,
        openai_server: ScriptedOpenAIServer,
    ) -> None:
        provider = OpenAICompatibleChatProvider()
        try:
            with pytest.raises(ValueError, match="tool_choice"):
                await provider.complete(
                    [ChatMessage(role="user", content="找成膜添加剂")],
                    self.chat_endpoint(openai_server.base_url),
                    tool_choice=ToolChoice.from_value("auto"),
                )
        finally:
            await provider.aclose()

        assert openai_server.requests == []

    async def test_openai_chat_provider_stream_merges_tool_call_deltas(self, 
        openai_server: ScriptedOpenAIServer,
    ) -> None:
        openai_server.chat_tool_calls = SEARCH_TOOL_CALLS
        provider = OpenAICompatibleChatProvider()
        try:
            chunks = [
                chunk
                async for chunk in provider.stream(
                    [ChatMessage(role="user", content="找成膜添加剂")],
                    self.chat_endpoint(openai_server.base_url),
                    tools=SEARCH_TOOLS,
                )
            ]
        finally:
            await provider.aclose()

        merged = [chunk.tool_calls for chunk in chunks if chunk.tool_calls]
        assert merged == [(SEARCH_TOOL_CALL,)]
        assert "".join(chunk.delta for chunk in chunks) == ""
        assert any(chunk.finish_reason == "tool_calls" for chunk in chunks)
        assert openai_server.requests[-1].body["tools"] == SEARCH_TOOL_PAYLOAD

    async def test_openai_chat_provider_serializes_assistant_tool_calls_and_tool_results(self, 
        openai_server: ScriptedOpenAIServer,
    ) -> None:
        openai_server.chat_reply = "已完成检索"
        provider = OpenAICompatibleChatProvider()
        messages = [
            ChatMessage(role="user", content="找成膜添加剂"),
            ChatMessage(role="assistant", content="", tool_calls=(SEARCH_TOOL_CALL,)),
            ChatMessage(
                role="tool",
                content='{"ok": true}',
                tool_call_id="call-1",
                name="search_compounds",
            ),
        ]
        try:
            response = await provider.complete(messages, self.chat_endpoint(openai_server.base_url))
        finally:
            await provider.aclose()

        assert response.content == "已完成检索"
        assert response.tool_calls == ()
        body = openai_server.requests[-1].body
        assert "tools" not in body
        assert body["messages"] == [
            {"role": "user", "content": "找成膜添加剂"},
            {
                "role": "assistant",
                "content": "",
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
            },
            {
                "role": "tool",
                "content": '{"ok": true}',
                "name": "search_compounds",
                "tool_call_id": "call-1",
            },
        ]

    async def test_openai_chat_provider_stream_merges_parallel_tool_calls(self, 
        openai_server: ScriptedOpenAIServer,
    ) -> None:
        openai_server.chat_tool_calls = [
            {
                "id": "call-1",
                "type": "function",
                "function": {"name": "search_compounds", "arguments": '{"query": "a"}'},
            },
            {
                "id": "call-2",
                "type": "function",
                "function": {"name": "get_compound", "arguments": '{"compound_id": "c1"}'},
            },
        ]
        provider = OpenAICompatibleChatProvider()
        try:
            chunks = [
                chunk
                async for chunk in provider.stream(
                    [ChatMessage(role="user", content="找化合物")],
                    self.chat_endpoint(openai_server.base_url),
                    tools=SEARCH_TOOLS,
                )
            ]
        finally:
            await provider.aclose()

        assert [chunk.tool_calls for chunk in chunks if chunk.tool_calls] == [
            (
                ToolCall(id="call-1", name="search_compounds", arguments='{"query": "a"}'),
                ToolCall(id="call-2", name="get_compound", arguments='{"compound_id": "c1"}'),
            )
        ]

    def test_tool_call_accumulator_merges_streamed_fragments(self) -> None:
        accumulator = ToolCallAccumulator()
        accumulator.merge(
            ToolCallFragment(index=0, id="call-1", name="search_compounds", arguments='{"que')
        )
        accumulator.merge(ToolCallFragment(index=0, arguments='ry": "成膜添加剂"}'))
        accumulator.merge(ToolCallFragment(index=0, name="ignored_duplicate", id="ignored"))

        call = accumulator.to_tool_call(0)
        assert call == ToolCall(
            id="call-1",
            name="search_compounds",
            arguments='{"query": "成膜添加剂"}',
        )
        assert ToolCallAccumulator().to_tool_call(0) is None

    def test_tool_call_accumulator_allocates_one_unique_fallback_id_per_call(self) -> None:
        anonymous = ToolCallAccumulator(arguments="{}")
        anonymous.merge(ToolCallFragment(index=1, name="list_templates", arguments=""))
        first = anonymous.to_tool_call(1)
        again = anonymous.to_tool_call(1)

        assert first is not None
        assert first == again
        assert first.name == "list_templates"
        assert first.arguments == "{}"
        assert first.id

        sibling = ToolCallAccumulator(arguments="{}")
        sibling.merge(ToolCallFragment(index=1, name="list_templates", arguments=""))
        other = sibling.to_tool_call(1)
        assert other is not None
        assert other.id != first.id

    async def test_openai_chat_provider_complete_generates_unique_missing_tool_call_ids(
        self, openai_server: ScriptedOpenAIServer
    ) -> None:
        openai_server.chat_reply = ""
        openai_server.chat_tool_calls = [
            {
                "type": "function",
                "function": {"name": "search_compounds", "arguments": '{"query": "a"}'},
            },
            {
                "type": "function",
                "function": {"name": "search_compounds", "arguments": '{"query": "b"}'},
            },
        ]
        provider = OpenAICompatibleChatProvider()
        try:
            first = await provider.complete(
                [ChatMessage(role="user", content="找成膜添加剂")],
                self.chat_endpoint(openai_server.base_url),
                tools=SEARCH_TOOLS,
            )
            second = await provider.complete(
                [ChatMessage(role="user", content="再找一次")],
                self.chat_endpoint(openai_server.base_url),
                tools=SEARCH_TOOLS,
            )
        finally:
            await provider.aclose()

        calls = (*first.tool_calls, *second.tool_calls)
        assert [call.arguments for call in calls] == [
            '{"query": "a"}',
            '{"query": "b"}',
            '{"query": "a"}',
            '{"query": "b"}',
        ]
        ids = [call.id for call in calls]
        assert all(ids)
        assert len(set(ids)) == len(ids)

    async def test_openai_chat_provider_stream_stabilizes_missing_tool_call_ids(
        self, openai_server: ScriptedOpenAIServer
    ) -> None:
        openai_server.chat_tool_calls = [
            {
                "type": "function",
                "function": {"name": "search_compounds", "arguments": '{"query": "a"}'},
            }
        ]
        provider = OpenAICompatibleChatProvider()
        try:
            first_chunks = [
                chunk
                async for chunk in provider.stream(
                    [ChatMessage(role="user", content="找成膜添加剂")],
                    self.chat_endpoint(openai_server.base_url),
                    tools=SEARCH_TOOLS,
                )
            ]
            second_chunks = [
                chunk
                async for chunk in provider.stream(
                    [ChatMessage(role="user", content="再找一次")],
                    self.chat_endpoint(openai_server.base_url),
                    tools=SEARCH_TOOLS,
                )
            ]
        finally:
            await provider.aclose()

        first_calls = [call for chunk in first_chunks for call in chunk.tool_calls]
        second_calls = [call for chunk in second_chunks for call in chunk.tool_calls]
        assert len(first_calls) == 1
        assert len(second_calls) == 1
        assert first_calls[0].arguments == '{"query": "a"}'
        assert first_calls[0].id
        assert second_calls[0].id
        assert first_calls[0].id != second_calls[0].id

    async def test_openai_chat_provider_stream_generates_distinct_ids_for_parallel_calls(
        self, openai_server: ScriptedOpenAIServer
    ) -> None:
        openai_server.chat_tool_calls = [
            {
                "type": "function",
                "function": {"name": "search_compounds", "arguments": '{"query": "a"}'},
            },
            {
                "type": "function",
                "function": {"name": "get_compound", "arguments": '{"compound_id": "c1"}'},
            },
        ]
        provider = OpenAICompatibleChatProvider()
        try:
            chunks = [
                chunk
                async for chunk in provider.stream(
                    [ChatMessage(role="user", content="找化合物")],
                    self.chat_endpoint(openai_server.base_url),
                    tools=SEARCH_TOOLS,
                )
            ]
        finally:
            await provider.aclose()

        calls = [call for chunk in chunks for call in chunk.tool_calls]
        assert [call.name for call in calls] == ["search_compounds", "get_compound"]
        assert [call.arguments for call in calls] == [
            '{"query": "a"}',
            '{"compound_id": "c1"}',
        ]
        assert all(call.id for call in calls)
        assert calls[0].id != calls[1].id

    @pytest.mark.parametrize("stream", [False, True], ids=["complete", "stream"])
    async def test_openai_chat_provider_sends_configured_max_tokens(
        self, openai_server: ScriptedOpenAIServer, stream: bool
    ) -> None:
        endpoint = ModelEndpoint(
            purpose=ModelPurpose.AGENT_MAIN,
            base_url=openai_server.base_url,
            model="Qwen/Qwen2.5-72B-Instruct",
            max_output_tokens=2048,
        )
        provider = OpenAICompatibleChatProvider()
        try:
            if stream:
                chunks = [
                    chunk
                    async for chunk in provider.stream(
                        [ChatMessage(role="user", content="你好")], endpoint
                    )
                ]
                assert chunks
            else:
                await provider.complete([ChatMessage(role="user", content="你好")], endpoint)
        finally:
            await provider.aclose()

        assert openai_server.requests[-1].body["max_tokens"] == 2048

    async def test_openai_chat_provider_maps_timeouts_and_malformed_stream_events(self) -> None:
        def timeout(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("read timed out", request=request)

        timed_out = OpenAICompatibleChatProvider(transport=httpx.MockTransport(timeout))
        try:
            with pytest.raises(ProviderUnavailableError, match="unreachable"):
                await timed_out.complete(
                    [ChatMessage(role="user", content="你好")],
                    self.chat_endpoint("https://vllm.example/v1"),
                )
        finally:
            await timed_out.aclose()

        def malformed_stream(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                text="data: not-json\n\n",
                headers={"Content-Type": "text/event-stream"},
            )

        bad_stream = OpenAICompatibleChatProvider(transport=httpx.MockTransport(malformed_stream))
        try:
            with pytest.raises(ProviderResponseError, match="malformed stream chunk"):
                async for _ in bad_stream.stream(
                    [ChatMessage(role="user", content="你好")],
                    self.chat_endpoint("https://vllm.example/v1"),
                ):
                    pass
        finally:
            await bad_stream.aclose()
