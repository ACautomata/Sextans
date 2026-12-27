from __future__ import annotations

from knowledge.adapter.llm.rewriter import LlmQueryRewriter
from sextans.llm.provider import (
    ChatResponse,
    LLMProvider,
    ModelPurpose,
    ProviderSettings,
    ScriptedChatProvider,
    ScriptedEmbeddingProvider,
)


class FakeChatModel:
    def __init__(self, content: str) -> None:
        self._content = content
        self.calls: list[object] = []

    async def complete(self, messages) -> ChatResponse:
        self.calls.append(messages)
        return ChatResponse(content=self._content, model="fake")


class TestKnowledgeRewriter:
    async def test_llm_rewriter_parses_json_array_and_filters_duplicates(self) -> None:
        model = FakeChatModel('["成膜添加剂 VC", "film forming additive", "成膜添加剂 VC", "第三"]')
        rewriter = LlmQueryRewriter(model)
        queries = await rewriter.rewrite("成膜添加剂", 0)
        assert queries == ["成膜添加剂 VC", "film forming additive", "第三"]
        assert model.calls

    async def test_llm_rewriter_returns_empty_for_unparseable_reply(self) -> None:
        rewriter = LlmQueryRewriter(FakeChatModel("抱歉，我无法改写"))
        assert await rewriter.rewrite("成膜添加剂", 0) == []
        rewriter = LlmQueryRewriter(FakeChatModel('{"not": "an array"}'))
        assert await rewriter.rewrite("成膜添加剂", 0) == []

    async def test_llm_rewriter_uses_shared_provider_knowledge_search_purpose(self) -> None:
        settings = ProviderSettings.from_env(
            {"LLM_PROVIDER": "scripted", "ALLOW_DEV_DEFAULTS": "true"}
        )
        provider = LLMProvider(
            settings,
            ScriptedChatProvider(responder=lambda messages: '["成膜添加剂 VC"]'),
            ScriptedEmbeddingProvider(),
        )
        chat_model = provider.chat_model(ModelPurpose.KNOWLEDGE_SEARCH)
        assert chat_model.purpose is ModelPurpose.KNOWLEDGE_SEARCH
        rewriter = LlmQueryRewriter(chat_model)
        assert await rewriter.rewrite("成膜添加剂", 0) == ["成膜添加剂 VC"]
