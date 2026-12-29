from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence

from sextans.llm.provider.anthropic import AnthropicChatProvider
from sextans.llm.provider.config import (
    CHAT_PURPOSES,
    ModelEndpoint,
    ModelPurpose,
    ProviderConfigError,
    ProviderKind,
    ProviderSettings,
)
from sextans.llm.provider.errors import ConnectivityCheck, ProviderStartupError
from sextans.llm.provider.messages import (
    ChatChunk,
    ChatMessage,
    ChatResponse,
    EmbeddingResponse,
    ToolChoice,
    ToolSpec,
)
from sextans.llm.provider.observed import ObservedInteraction
from sextans.llm.provider.openai_compatible import (
    OpenAICompatibleChatProvider,
    OpenAICompatibleEmbeddingProvider,
)
from sextans.llm.provider.openai_responses import OpenAIResponsesChatProvider
from sextans.llm.provider.protocols import ChatProvider, EmbeddingProvider
from sextans.llm.provider.scripted import ScriptedChatProvider, ScriptedEmbeddingProvider


class ProviderObservationError(RuntimeError):
    """Carries already observed request/error facts when completion cannot return a response."""

    def __init__(self, interactions: tuple[ObservedInteraction, ...], cause: Exception) -> None:
        super().__init__(str(cause))
        self.interactions = interactions
        self.cause = cause


class ChatModel:
    """A chat provider bound to one configured purpose and endpoint."""

    def __init__(self, provider: ChatProvider, endpoint: ModelEndpoint) -> None:
        self._provider = provider
        self._endpoint = endpoint

    @property
    def endpoint(self) -> ModelEndpoint:
        return self._endpoint

    @property
    def model_name(self) -> str:
        return self._endpoint.model

    @property
    def purpose(self) -> ModelPurpose:
        return self._endpoint.purpose

    @staticmethod
    def _checked_tool_choice(
        tools: Sequence[ToolSpec], tool_choice: ToolChoice | None
    ) -> ToolChoice | None:
        if tool_choice is None:
            return None
        return tool_choice.validate_for(tools)

    async def stream(
        self,
        messages: Sequence[ChatMessage],
        tools: Sequence[ToolSpec] = (),
        tool_choice: ToolChoice | None = None,
    ) -> AsyncIterator[ChatChunk]:
        choice = self._checked_tool_choice(tools, tool_choice)
        async for chunk in self._provider.stream(
            messages, self._endpoint, tools=tools, tool_choice=choice
        ):
            yield chunk

    async def stream_observed(
        self,
        messages: Sequence[ChatMessage],
        tools: Sequence[ToolSpec] = (),
        tool_choice: ToolChoice | None = None,
    ) -> AsyncIterator[ChatChunk | ObservedInteraction]:
        choice = self._checked_tool_choice(tools, tool_choice)
        observed = getattr(self._provider, "observed_stream", None)
        if observed is None:
            async for chunk in self._provider.stream(
                messages, self._endpoint, tools=tools, tool_choice=choice
            ):
                yield chunk
            return
        async for event in observed(
            messages, self._endpoint, tools=tools, tool_choice=choice
        ):
            yield event

    async def complete_observed(
        self,
        messages: Sequence[ChatMessage],
        tools: Sequence[ToolSpec] = (),
        tool_choice: ToolChoice | None = None,
    ) -> tuple[ChatResponse, tuple[ObservedInteraction, ...]]:
        choice = self._checked_tool_choice(tools, tool_choice)
        observed = getattr(self._provider, "observed_complete", None)
        if observed is None:
            return (
                await self._provider.complete(
                    messages, self._endpoint, tools=tools, tool_choice=choice
                ),
                (),
            )
        result = await observed(
            messages, self._endpoint, tools=tools, tool_choice=choice
        )
        if result.error is not None:
            raise ProviderObservationError(result.interactions, result.error)
        assert result.response is not None
        return result.response, result.interactions

    async def complete(
        self,
        messages: Sequence[ChatMessage],
        tools: Sequence[ToolSpec] = (),
        tool_choice: ToolChoice | None = None,
    ) -> ChatResponse:
        choice = self._checked_tool_choice(tools, tool_choice)
        return await self._provider.complete(
            messages, self._endpoint, tools=tools, tool_choice=choice
        )

    async def check_connectivity(self) -> None:
        await self._provider.check_connectivity(self._endpoint)


class EmbeddingModel:
    """An embedding provider bound to one configured purpose and endpoint."""

    def __init__(self, provider: EmbeddingProvider, endpoint: ModelEndpoint) -> None:
        self._provider = provider
        self._endpoint = endpoint

    @property
    def endpoint(self) -> ModelEndpoint:
        return self._endpoint

    @property
    def model_name(self) -> str:
        return self._endpoint.model

    async def embed(self, texts: Sequence[str]) -> EmbeddingResponse:
        return await self._provider.embed(texts, self._endpoint)

    async def check_connectivity(self) -> None:
        await self._provider.check_connectivity(self._endpoint)


class LLMProvider:
    """Shared entry point for agent-runtime and knowledge MCP model access."""

    def __init__(
        self,
        settings: ProviderSettings,
        chat_provider: ChatProvider,
        embedding_provider: EmbeddingProvider,
        chat_providers: Mapping[ProviderKind, ChatProvider] | None = None,
    ) -> None:
        self._settings = settings
        self._chat_provider = chat_provider
        self._embedding_provider = embedding_provider
        self._chat_providers: dict[ProviderKind, ChatProvider] = dict(chat_providers or {})

    @classmethod
    def from_settings(cls, settings: ProviderSettings) -> LLMProvider:
        chat_kinds = {settings.endpoint(purpose).provider for purpose in CHAT_PURPOSES}
        chat_providers = {
            kind: cls._build_chat_provider(kind, settings) for kind in chat_kinds
        }
        fallback = chat_providers.get(settings.provider) or next(iter(chat_providers.values()))
        embedding_kind = settings.endpoint(ModelPurpose.EMBEDDING).provider
        embedding_provider: EmbeddingProvider = (
            ScriptedEmbeddingProvider()
            if embedding_kind is ProviderKind.SCRIPTED
            else OpenAICompatibleEmbeddingProvider()
        )
        return cls(settings, fallback, embedding_provider, chat_providers=chat_providers)

    @classmethod
    def _build_chat_provider(
        cls, kind: ProviderKind, settings: ProviderSettings
    ) -> ChatProvider:
        if kind is ProviderKind.SCRIPTED:
            return ScriptedChatProvider(delay_seconds=settings.scripted_delay_seconds)
        if kind is ProviderKind.OPENAI_RESPONSES:
            return OpenAIResponsesChatProvider()
        if kind is ProviderKind.ANTHROPIC:
            return AnthropicChatProvider()
        return OpenAICompatibleChatProvider()

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> LLMProvider:
        return cls.from_settings(ProviderSettings.from_env(environ))

    @property
    def settings(self) -> ProviderSettings:
        return self._settings

    def _chat_provider_for(self, purpose: ModelPurpose) -> ChatProvider:
        endpoint = self._settings.endpoint(purpose)
        provider = self._chat_providers.get(endpoint.provider)
        return self._chat_provider if provider is None else provider

    def chat_model(self, purpose: ModelPurpose = ModelPurpose.AGENT_MAIN) -> ChatModel:
        if purpose is ModelPurpose.EMBEDDING:
            raise ProviderConfigError("purpose 'embedding' is not a chat purpose")
        return ChatModel(self._chat_provider_for(purpose), self._settings.endpoint(purpose))

    def embedding_model(self, purpose: ModelPurpose = ModelPurpose.EMBEDDING) -> EmbeddingModel:
        if purpose is not ModelPurpose.EMBEDDING:
            raise ProviderConfigError(f"purpose {purpose.value!r} is not an embedding purpose")
        return EmbeddingModel(self._embedding_provider, self._settings.endpoint(purpose))

    async def _check(self, purpose: ModelPurpose) -> ConnectivityCheck:
        endpoint = self._settings.endpoint(purpose)
        try:
            if purpose is ModelPurpose.EMBEDDING:
                await self._embedding_provider.check_connectivity(endpoint)
            else:
                await self._chat_provider_for(purpose).check_connectivity(endpoint)
        except Exception as exc:
            return ConnectivityCheck(
                purpose=purpose,
                model=endpoint.model,
                base_url=endpoint.base_url,
                ok=False,
                detail=str(exc),
            )
        return ConnectivityCheck(
            purpose=purpose,
            model=endpoint.model,
            base_url=endpoint.base_url,
            ok=True,
            detail="ok",
        )

    async def check_connectivity(self) -> list[ConnectivityCheck]:
        return list(await asyncio.gather(*(self._check(purpose) for purpose in ModelPurpose)))

    async def validate_startup(self) -> None:
        checks = await self.check_connectivity()
        failures = [check for check in checks if not check.ok]
        if failures:
            raise ProviderStartupError(failures)

    async def aclose(self) -> None:
        providers: list[ChatProvider | EmbeddingProvider] = [
            *self._chat_providers.values(),
            self._chat_provider,
            self._embedding_provider,
        ]
        closed: set[int] = set()
        for provider in providers:
            if id(provider) in closed:
                continue
            closed.add(id(provider))
            await provider.aclose()
