from __future__ import annotations

from sextans.llm.provider import (
    ChatMessage,
    EmbeddingResponse,
    ModelEndpoint,
    ModelPurpose,
    ScriptedChatProvider,
    ScriptedEmbeddingProvider,
)


class TestScriptedProvider:
    def chat_endpoint(self) -> ModelEndpoint:
        return ModelEndpoint(
            purpose=ModelPurpose.AGENT_MAIN,
            base_url="http://vllm:8000/v1",
            model="scripted-model",
        )

    def embedding_endpoint(self) -> ModelEndpoint:
        return ModelEndpoint(
            purpose=ModelPurpose.EMBEDDING,
            base_url="http://vllm:8000/v1",
            model="bge-m3",
        )

    async def test_scripted_chat_provider_streams_deterministic_reply(self) -> None:
        provider = ScriptedChatProvider(delay_seconds=0, chunk_size=4)
        messages = [ChatMessage(role="user", content="你好")]

        chunks = [chunk async for chunk in provider.stream(messages, self.chat_endpoint())]
        text = "".join(chunk.delta for chunk in chunks)

        assert "你好" in text
        assert len(chunks) > 1
        assert text == (await provider.complete(messages, self.chat_endpoint())).content

    async def test_scripted_chat_provider_accepts_custom_responder(self) -> None:
        provider = ScriptedChatProvider(
            responder=lambda messages: f"echo:{messages[-1].content}", delay_seconds=0
        )
        response = await provider.complete(
            [ChatMessage(role="user", content="abc")], self.chat_endpoint()
        )
        assert response.content == "echo:abc"
        assert response.model == "scripted-model"

    async def test_scripted_chat_provider_connectivity_always_ok(self) -> None:
        provider = ScriptedChatProvider()
        await provider.check_connectivity(self.chat_endpoint())
        await provider.aclose()

    async def test_scripted_embedding_provider_is_deterministic(self) -> None:
        provider = ScriptedEmbeddingProvider(dimension=8)
        endpoint = self.embedding_endpoint()

        first = await provider.embed(["电解液", "电解液", "正极材料"], endpoint)
        second = await provider.embed(["电解液"], endpoint)

        assert isinstance(first, EmbeddingResponse)
        assert first.model == "bge-m3"
        assert len(first.vectors) == 3
        assert all(len(vector) == 8 for vector in first.vectors)
        assert first.vectors[0] == first.vectors[1]
        assert first.vectors[0] != first.vectors[2]
        assert first.vectors[0] == second.vectors[0]
        assert all(-1.0 <= value <= 1.0 for value in first.vectors[0])

    async def test_scripted_embedding_provider_connectivity_always_ok(self) -> None:
        provider = ScriptedEmbeddingProvider(dimension=4)
        await provider.check_connectivity(self.embedding_endpoint())
        await provider.aclose()
