from __future__ import annotations

import pytest
from fake_openai_server import ScriptedOpenAIServer
from sextans.llm.provider import (
    ChatChunk,
    ChatMessage,
    ChatModel,
    ChatResponse,
    LLMProvider,
    ModelEndpoint,
    ModelPurpose,
    ProviderConfigError,
    ProviderKind,
    ProviderSettings,
    ProviderStartupError,
    ToolChoice,
    ToolSpec,
)
from sextans.llm.provider.observed import ObservedCompletion

SEARCH_TOOL = ToolSpec(
    name="search_compounds",
    description="按关键词检索化合物库",
    parameters={"type": "object", "properties": {}},
)


class RecordingChatProvider:
    """Records each provider call made through the bound ChatModel wrapper."""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def _record(self, method: str, tools, tool_choice) -> None:
        self.calls.append(
            {"method": method, "tools": tuple(tools), "tool_choice": tool_choice}
        )

    async def stream(self, messages, endpoint, tools=(), tool_choice=None):
        self._record("stream", tools, tool_choice)
        yield ChatChunk(delta="ok")

    async def complete(self, messages, endpoint, tools=(), tool_choice=None):
        self._record("complete", tools, tool_choice)
        return ChatResponse(content="ok", model=endpoint.model)

    async def observed_stream(self, messages, endpoint, tools=(), tool_choice=None):
        self._record("observed_stream", tools, tool_choice)
        yield ChatChunk(delta="ok")

    async def observed_complete(self, messages, endpoint, tools=(), tool_choice=None):
        self._record("observed_complete", tools, tool_choice)
        return ObservedCompletion(
            ChatResponse(content="ok", model=endpoint.model), ()
        )

    async def check_connectivity(self, endpoint) -> None:
        return None

    async def aclose(self) -> None:
        return None


class PlainChatProvider:
    """Provider without observed_* extensions, exercising the wrapper fallback path."""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def _record(self, method: str, tools, tool_choice) -> None:
        self.calls.append(
            {"method": method, "tools": tuple(tools), "tool_choice": tool_choice}
        )

    async def stream(self, messages, endpoint, tools=(), tool_choice=None):
        self._record("stream", tools, tool_choice)
        yield ChatChunk(delta="ok")

    async def complete(self, messages, endpoint, tools=(), tool_choice=None):
        self._record("complete", tools, tool_choice)
        return ChatResponse(content="ok", model=endpoint.model)

    async def check_connectivity(self, endpoint) -> None:
        return None

    async def aclose(self) -> None:
        return None


class TestProvider:
    def openai_settings(self, base_url: str, **overrides: str) -> ProviderSettings:
        env = {
            "LLM_PROVIDER": "openai_compatible",
            "VLLM_BASE_URL": base_url,
            "EMBEDDING_BASE_URL": base_url,
            "MODEL_NAME": "Qwen/Qwen2.5-72B-Instruct",
            "EMBEDDING_MODEL": "bge-m3",
            "LLM_CONNECTIVITY_TIMEOUT_SECONDS": "2",
        }
        env.update(overrides)
        return ProviderSettings.from_env(env)

    def test_provider_routes_purposes_to_configured_models(self) -> None:
        settings = ProviderSettings.from_env(
            {
                "LLM_PROVIDER": "openai_compatible",
                "MODEL_NAME": "main-model",
                "AUTO_REVIEW_MODEL": "review-model",
                "PRESENTATION_REVIEW_MODEL": "presentation-model",
                "KNOWLEDGE_SEARCH_MODEL": "knowledge-model",
                "EMBEDDING_MODEL": "embed-model",
            }
        )
        provider = LLMProvider.from_settings(settings)

        assert provider.chat_model(ModelPurpose.AGENT_MAIN).model_name == "main-model"
        assert provider.chat_model(ModelPurpose.AUTO_REVIEW).model_name == "review-model"
        assert (
            provider.chat_model(ModelPurpose.PRESENTATION_REVIEW).model_name
            == "presentation-model"
        )
        assert provider.chat_model(ModelPurpose.KNOWLEDGE_SEARCH).model_name == "knowledge-model"
        assert provider.embedding_model().model_name == "embed-model"
        assert provider.chat_model().purpose is ModelPurpose.AGENT_MAIN

        with pytest.raises(ProviderConfigError, match="embedding"):
            provider.chat_model(ModelPurpose.EMBEDDING)
        with pytest.raises(ProviderConfigError, match="agent_main"):
            provider.embedding_model(ModelPurpose.AGENT_MAIN)

    async def test_scripted_provider_streams_through_bound_chat_model(self) -> None:
        settings = ProviderSettings.from_env(
            {"ALLOW_DEV_DEFAULTS": "true", "FAKE_LLM_DELAY_SECONDS": "0"}
        )
        provider = LLMProvider.from_settings(settings)
        try:
            chat = provider.chat_model(ModelPurpose.AGENT_MAIN)
            chunks = [chunk async for chunk in chat.stream([ChatMessage("user", "你好")])]
            assert "你好" in "".join(chunk.delta for chunk in chunks)
            embedding = await provider.embedding_model().embed(["电解液"])
            assert len(embedding.vectors) == 1
            assert len(embedding.vectors[0]) == 1024
            checks = await provider.check_connectivity()
            assert all(check.ok for check in checks)
            await provider.validate_startup()
        finally:
            await provider.aclose()

    async def test_validate_startup_raises_clear_error_listing_all_failures(self) -> None:
        settings = self.openai_settings("http://127.0.0.1:1/v1")
        provider = LLMProvider.from_settings(settings)
        try:
            with pytest.raises(ProviderStartupError) as exc_info:
                await provider.validate_startup()
        finally:
            await provider.aclose()

        error = exc_info.value
        assert len(error.failures) == 5
        message = str(error)
        for purpose in ModelPurpose:
            assert purpose.value in message
        assert "Qwen/Qwen2.5-72B-Instruct" in message
        assert "bge-m3" in message
        assert "http://127.0.0.1:1/v1" in message

    async def test_check_connectivity_reports_failures_without_raising(self) -> None:
        provider = LLMProvider.from_settings(self.openai_settings("http://127.0.0.1:1/v1"))
        try:
            checks = await provider.check_connectivity()
        finally:
            await provider.aclose()
        assert len(checks) == 5
        assert all(not check.ok for check in checks)
        assert all(check.detail for check in checks)

    async def test_validate_startup_passes_against_openai_compatible_server(self, 
        openai_server: ScriptedOpenAIServer,
    ) -> None:
        openai_server.models = ["main-model", "review-model", "knowledge-model", "bge-m3"]
        settings = self.openai_settings(
            openai_server.base_url,
            MODEL_NAME="main-model",
            AUTO_REVIEW_MODEL="review-model",
            KNOWLEDGE_SEARCH_MODEL="knowledge-model",
            EMBEDDING_MODEL="bge-m3",
        )
        provider = LLMProvider.from_settings(settings)
        try:
            await provider.validate_startup()
            checks = await provider.check_connectivity()
            assert all(check.ok for check in checks)
            chat = provider.chat_model(ModelPurpose.AGENT_MAIN)
            chunks = [chunk async for chunk in chat.stream([ChatMessage("user", "你好")])]
            assert "".join(chunk.delta for chunk in chunks) == "你好"
            embedding = await provider.embedding_model().embed(["a", "b"])
            assert len(embedding.vectors) == 2
        finally:
            await provider.aclose()

    async def test_validate_startup_names_missing_model(self, 
        openai_server: ScriptedOpenAIServer,
    ) -> None:
        openai_server.models = ["main-model", "bge-m3"]
        settings = self.openai_settings(
            openai_server.base_url,
            MODEL_NAME="main-model",
            AUTO_REVIEW_MODEL="missing-review-model",
            KNOWLEDGE_SEARCH_MODEL="main-model",
            EMBEDDING_MODEL="bge-m3",
        )
        provider = LLMProvider.from_settings(settings)
        try:
            with pytest.raises(ProviderStartupError) as exc_info:
                await provider.validate_startup()
        finally:
            await provider.aclose()
        assert [failure.purpose for failure in exc_info.value.failures] == [
            ModelPurpose.AUTO_REVIEW
        ]
        assert "missing-review-model" in str(exc_info.value)
        assert "not served" in str(exc_info.value)

    async def test_provider_routes_per_purpose_protocols_to_matching_endpoints(
        self, openai_server: ScriptedOpenAIServer
    ) -> None:
        openai_server.models = ["qwen-main", "claude-review", "gpt-knowledge", "bge-m3"]
        openai_server.chat_reply = "协议路由成功"
        settings = ProviderSettings.from_env(
            {
                "LLM_PROVIDER": "openai_compatible",
                "VLLM_BASE_URL": openai_server.base_url,
                "MODEL_NAME": "qwen-main",
                "EMBEDDING_BASE_URL": openai_server.base_url,
                "EMBEDDING_MODEL": "bge-m3",
                "AUTO_REVIEW_PROVIDER": "anthropic",
                "AUTO_REVIEW_BASE_URL": openai_server.root_url,
                "AUTO_REVIEW_MODEL": "claude-review",
                "AUTO_REVIEW_API_KEY": "anthropic-key",
                "KNOWLEDGE_SEARCH_PROVIDER": "openai_responses",
                "KNOWLEDGE_SEARCH_BASE_URL": openai_server.root_url,
                "KNOWLEDGE_SEARCH_MODEL": "gpt-knowledge",
                "KNOWLEDGE_SEARCH_API_KEY": "responses-key",
                "LLM_CONNECTIVITY_TIMEOUT_SECONDS": "2",
            }
        )
        assert settings.endpoint(ModelPurpose.AUTO_REVIEW).provider is ProviderKind.ANTHROPIC
        assert settings.endpoint(ModelPurpose.KNOWLEDGE_SEARCH).provider is (
            ProviderKind.OPENAI_RESPONSES
        )
        provider = LLMProvider.from_settings(settings)
        try:
            await provider.validate_startup()
            main = await provider.chat_model(ModelPurpose.AGENT_MAIN).complete(
                [ChatMessage(role="user", content="你好")]
            )
            review = await provider.chat_model(ModelPurpose.AUTO_REVIEW).complete(
                [ChatMessage(role="user", content="审核")]
            )
            knowledge = await provider.chat_model(ModelPurpose.KNOWLEDGE_SEARCH).complete(
                [ChatMessage(role="user", content="检索")]
            )
            embedding = await provider.embedding_model().embed(["a"])
        finally:
            await provider.aclose()

        assert main.content == "协议路由成功"
        assert review.content == "协议路由成功"
        assert knowledge.content == "协议路由成功"
        assert len(embedding.vectors) == 1

        post_paths = [
            request.path
            for request in openai_server.requests
            if request.method == "POST"
        ]
        assert post_paths == [
            "/v1/embeddings",
            "/v1/chat/completions",
            "/v1/messages",
            "/v1/responses",
            "/v1/embeddings",
        ]
        anthropic_request = next(
            request for request in openai_server.requests if request.path == "/v1/messages"
        )
        assert anthropic_request.headers["x-api-key"] == "anthropic-key"
        assert anthropic_request.headers["anthropic-version"] == "2023-06-01"
        responses_request = next(
            request for request in openai_server.requests if request.path == "/v1/responses"
        )
        assert responses_request.headers["authorization"] == "Bearer responses-key"
        assert responses_request.body["input"] == [{"role": "user", "content": "检索"}]

    async def test_global_anthropic_provider_routes_chat_and_keeps_openai_embedding(
        self, openai_server: ScriptedOpenAIServer
    ) -> None:
        openai_server.models = ["claude-main"]
        openai_server.chat_reply = "anthropic 回复"
        settings = ProviderSettings.from_env(
            {
                "LLM_PROVIDER": "anthropic",
                "ANTHROPIC_BASE_URL": openai_server.root_url,
                "ANTHROPIC_API_KEY": "anthropic-key",
                "ANTHROPIC_MODEL": "claude-main",
                "VLLM_BASE_URL": openai_server.base_url,
                "EMBEDDING_BASE_URL": openai_server.base_url,
                "EMBEDDING_MODEL": "bge-m3",
                "LLM_CONNECTIVITY_TIMEOUT_SECONDS": "2",
            }
        )
        provider = LLMProvider.from_settings(settings)
        try:
            await provider.validate_startup()
            reply = await provider.chat_model(ModelPurpose.AUTO_REVIEW).complete(
                [ChatMessage(role="user", content="审核")]
            )
            embedding = await provider.embedding_model().embed(["a"])
        finally:
            await provider.aclose()

        assert reply.content == "anthropic 回复"
        assert len(embedding.vectors) == 1
        post_paths = [
            request.path for request in openai_server.requests if request.method == "POST"
        ]
        assert post_paths == ["/v1/embeddings", "/v1/messages", "/v1/embeddings"]
        chat_request = next(
            request for request in openai_server.requests if request.path == "/v1/messages"
        )
        assert chat_request.headers["x-api-key"] == "anthropic-key"
        assert chat_request.body["model"] == "claude-main"

class TestChatModelToolChoice:
    def endpoint(self) -> ModelEndpoint:
        return ModelEndpoint(
            purpose=ModelPurpose.AGENT_MAIN,
            base_url="http://vllm:8000/v1",
            model="main-model",
        )

    async def test_complete_forwards_tools_and_tool_choice(self) -> None:
        provider = RecordingChatProvider()
        chat = ChatModel(provider, self.endpoint())
        choice = ToolChoice.from_value("required")

        response = await chat.complete(
            [ChatMessage(role="user", content="你好")],
            tools=(SEARCH_TOOL,),
            tool_choice=choice,
        )

        assert response.content == "ok"
        assert provider.calls == [
            {"method": "complete", "tools": (SEARCH_TOOL,), "tool_choice": choice}
        ]

    async def test_complete_passes_empty_tools_uniformly(self) -> None:
        provider = RecordingChatProvider()
        chat = ChatModel(provider, self.endpoint())

        await chat.complete([ChatMessage(role="user", content="你好")])

        assert provider.calls == [
            {"method": "complete", "tools": (), "tool_choice": None}
        ]

    async def test_stream_forwards_tools_and_tool_choice(self) -> None:
        provider = RecordingChatProvider()
        chat = ChatModel(provider, self.endpoint())
        choice = ToolChoice.from_value("search_compounds")

        chunks = [
            chunk
            async for chunk in chat.stream(
                [ChatMessage(role="user", content="你好")],
                tools=(SEARCH_TOOL,),
                tool_choice=choice,
            )
        ]

        assert [chunk.delta for chunk in chunks] == ["ok"]
        assert provider.calls == [
            {"method": "stream", "tools": (SEARCH_TOOL,), "tool_choice": choice}
        ]

    async def test_stream_passes_empty_tools_uniformly(self) -> None:
        provider = RecordingChatProvider()
        chat = ChatModel(provider, self.endpoint())

        chunks = [chunk async for chunk in chat.stream([ChatMessage(role="user", content="你好")])]

        assert [chunk.delta for chunk in chunks] == ["ok"]
        assert provider.calls == [
            {"method": "stream", "tools": (), "tool_choice": None}
        ]

    async def test_observed_paths_forward_tools_and_tool_choice(self) -> None:
        provider = RecordingChatProvider()
        chat = ChatModel(provider, self.endpoint())
        choice = ToolChoice.from_value("auto")
        messages = [ChatMessage(role="user", content="你好")]

        events = [
            event
            async for event in chat.stream_observed(
                messages, tools=(SEARCH_TOOL,), tool_choice=choice
            )
        ]
        response, interactions = await chat.complete_observed(
            messages, tools=(SEARCH_TOOL,), tool_choice=choice
        )

        assert [event.delta for event in events if isinstance(event, ChatChunk)] == ["ok"]
        assert response.content == "ok"
        assert interactions == ()
        assert provider.calls == [
            {"method": "observed_stream", "tools": (SEARCH_TOOL,), "tool_choice": choice},
            {"method": "observed_complete", "tools": (SEARCH_TOOL,), "tool_choice": choice},
        ]

    @pytest.mark.parametrize("choice", ["missing_tool", "auto"])
    async def test_rejects_invalid_tool_choice_without_calling_provider(
        self, choice: str
    ) -> None:
        provider = RecordingChatProvider()
        chat = ChatModel(provider, self.endpoint())
        tools = (SEARCH_TOOL,) if choice == "missing_tool" else ()
        with pytest.raises(ValueError, match="tool_choice"):
            await chat.complete(
                [ChatMessage(role="user", content="你好")],
                tools=tools,
                tool_choice=ToolChoice.from_value(choice),
            )
        assert provider.calls == []

    async def test_observed_paths_fall_back_to_plain_provider_once(self) -> None:
        provider = PlainChatProvider()
        chat = ChatModel(provider, self.endpoint())
        choice = ToolChoice.from_value("search_compounds")
        messages = [ChatMessage(role="user", content="你好")]

        events = [
            event
            async for event in chat.stream_observed(
                messages, tools=(SEARCH_TOOL,), tool_choice=choice
            )
        ]
        response, interactions = await chat.complete_observed(
            messages, tools=(SEARCH_TOOL,), tool_choice=choice
        )

        assert [event.delta for event in events if isinstance(event, ChatChunk)] == ["ok"]
        assert response.content == "ok"
        assert interactions == ()
        assert provider.calls == [
            {"method": "stream", "tools": (SEARCH_TOOL,), "tool_choice": choice},
            {"method": "complete", "tools": (SEARCH_TOOL,), "tool_choice": choice},
        ]

    async def test_observed_paths_reject_invalid_tool_choice_before_provider(self) -> None:
        provider = PlainChatProvider()
        chat = ChatModel(provider, self.endpoint())
        messages = [ChatMessage(role="user", content="你好")]
        with pytest.raises(ValueError, match="tool_choice"):
            [
                event
                async for event in chat.stream_observed(
                    messages,
                    tools=(SEARCH_TOOL,),
                    tool_choice=ToolChoice.from_value("missing_tool"),
                )
            ]
        with pytest.raises(ValueError, match="tool_choice"):
            await chat.complete_observed(
                messages,
                tools=(SEARCH_TOOL,),
                tool_choice=ToolChoice.from_value("missing_tool"),
            )
        assert provider.calls == []
