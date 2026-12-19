from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from typing import Protocol

from sextans_llm_provider.config import ModelEndpoint
from sextans_llm_provider.messages import (
    ChatChunk,
    ChatMessage,
    ChatResponse,
    EmbeddingResponse,
    ToolSpec,
)


class ChatProvider(Protocol):
    """Vendor-neutral chat completion provider."""

    def stream(
        self,
        messages: Sequence[ChatMessage],
        endpoint: ModelEndpoint,
        tools: Sequence[ToolSpec] = (),
    ) -> AsyncIterator[ChatChunk]: ...

    async def complete(
        self,
        messages: Sequence[ChatMessage],
        endpoint: ModelEndpoint,
        tools: Sequence[ToolSpec] = (),
    ) -> ChatResponse: ...

    async def check_connectivity(self, endpoint: ModelEndpoint) -> None: ...

    async def aclose(self) -> None: ...


class EmbeddingProvider(Protocol):
    """Vendor-neutral embedding provider."""

    async def embed(
        self, texts: Sequence[str], endpoint: ModelEndpoint
    ) -> EmbeddingResponse: ...

    async def check_connectivity(self, endpoint: ModelEndpoint) -> None: ...

    async def aclose(self) -> None: ...
