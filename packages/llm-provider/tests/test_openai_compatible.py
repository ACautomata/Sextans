from __future__ import annotations

import pytest
from fake_openai_server import ScriptedOpenAIServer
from sextans_llm_provider import (
    ChatMessage,
    ModelEndpoint,
    ModelPurpose,
    OpenAICompatibleChatProvider,
    OpenAICompatibleEmbeddingProvider,
    ProviderResponseError,
    ProviderUnavailableError,
)


def chat_endpoint(base_url: str, api_key: str | None = "secret") -> ModelEndpoint:
    return ModelEndpoint(
        purpose=ModelPurpose.AGENT_MAIN,
        base_url=base_url,
        model="Qwen/Qwen2.5-72B-Instruct",
        api_key=api_key,
        connectivity_timeout_seconds=2.0,
    )


def embedding_endpoint(base_url: str, api_key: str | None = "secret") -> ModelEndpoint:
    return ModelEndpoint(
        purpose=ModelPurpose.EMBEDDING,
        base_url=base_url,
        model="bge-m3",
        api_key=api_key,
        connectivity_timeout_seconds=2.0,
    )


async def test_openai_chat_provider_streams_sse_deltas(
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
            async for chunk in provider.stream(messages, chat_endpoint(openai_server.base_url))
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


async def test_openai_chat_provider_omits_authorization_without_api_key(
    openai_server: ScriptedOpenAIServer,
) -> None:
    provider = OpenAICompatibleChatProvider()
    try:
        await provider.complete(
            [ChatMessage(role="user", content="你好")],
            chat_endpoint(openai_server.base_url, api_key=None),
        )
    finally:
        await provider.aclose()
    assert "authorization" not in openai_server.requests[-1].headers


async def test_openai_chat_provider_complete_returns_content_and_usage(
    openai_server: ScriptedOpenAIServer,
) -> None:
    openai_server.chat_reply = "完整回复"
    provider = OpenAICompatibleChatProvider()
    try:
        response = await provider.complete(
            [ChatMessage(role="user", content="你好")],
            chat_endpoint(openai_server.base_url),
        )
    finally:
        await provider.aclose()

    assert response.content == "完整回复"
    assert response.model == "Qwen/Qwen2.5-72B-Instruct"
    assert response.usage is not None
    assert response.usage.prompt_tokens == 3
    assert openai_server.requests[-1].body["stream"] is False


async def test_openai_chat_provider_connectivity_checks_served_model(
    openai_server: ScriptedOpenAIServer,
) -> None:
    provider = OpenAICompatibleChatProvider()
    try:
        await provider.check_connectivity(chat_endpoint(openai_server.base_url))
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


async def test_openai_chat_provider_reports_unreachable_endpoint_clearly() -> None:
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


async def test_openai_chat_provider_raises_on_http_error(
    openai_server: ScriptedOpenAIServer,
) -> None:
    openai_server.error_status = 503
    provider = OpenAICompatibleChatProvider()
    try:
        with pytest.raises(ProviderUnavailableError, match="503"):
            await provider.complete(
                [ChatMessage(role="user", content="你好")],
                chat_endpoint(openai_server.base_url),
            )
    finally:
        await provider.aclose()


async def test_openai_chat_provider_raises_on_malformed_response(
    openai_server: ScriptedOpenAIServer,
) -> None:
    openai_server.malformed_chat_body = True
    provider = OpenAICompatibleChatProvider()
    try:
        with pytest.raises(ProviderResponseError):
            await provider.complete(
                [ChatMessage(role="user", content="你好")],
                chat_endpoint(openai_server.base_url),
            )
    finally:
        await provider.aclose()


async def test_openai_embedding_provider_posts_to_v1_embeddings(
    openai_server: ScriptedOpenAIServer,
) -> None:
    openai_server.embedding_dimension = 3
    provider = OpenAICompatibleEmbeddingProvider()
    try:
        response = await provider.embed(
            ["电解液", "正极材料"],
            embedding_endpoint(openai_server.root_url, api_key=None),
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


async def test_openai_embedding_provider_connectivity_calls_embeddings(
    openai_server: ScriptedOpenAIServer,
) -> None:
    provider = OpenAICompatibleEmbeddingProvider()
    try:
        await provider.check_connectivity(embedding_endpoint(openai_server.base_url))
        assert openai_server.requests[-1].path == "/v1/embeddings"
        openai_server.error_status = 404
        with pytest.raises(ProviderUnavailableError, match="embedding"):
            await provider.check_connectivity(embedding_endpoint(openai_server.base_url))
    finally:
        await provider.aclose()


async def test_openai_embedding_provider_rejects_mismatched_vector_count(
    openai_server: ScriptedOpenAIServer,
) -> None:
    openai_server.embedding_count_override = 1
    provider = OpenAICompatibleEmbeddingProvider()
    try:
        with pytest.raises(ProviderResponseError, match="expected 2 embeddings"):
            await provider.embed(
                ["a", "b"], embedding_endpoint(openai_server.base_url)
            )
    finally:
        await provider.aclose()


async def test_openai_embedding_provider_handles_empty_input(
    openai_server: ScriptedOpenAIServer,
) -> None:
    provider = OpenAICompatibleEmbeddingProvider()
    try:
        response = await provider.embed([], embedding_endpoint(openai_server.base_url))
    finally:
        await provider.aclose()
    assert response.vectors == ()
    assert openai_server.requests == []
