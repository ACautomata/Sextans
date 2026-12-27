from __future__ import annotations

import asyncio
import hashlib
import math
from collections.abc import AsyncIterator, Callable, Sequence

from sextans.llm.provider.config import ModelEndpoint
from sextans.llm.provider.messages import (
    ChatChunk,
    ChatMessage,
    ChatResponse,
    EmbeddingResponse,
    ToolChoice,
    ToolSpec,
)

DEFAULT_SCRIPTED_REPLY_TEMPLATE = (
    "（演示回复）已收到你的消息：{user_text}\n\n"
    "这是脚本化假模型返回的流式回复，用于验证登录 → 发起会话 → 流式对话链路。"
)


class ScriptedChatProvider:
    """Deterministic fake chat provider used by the walking skeleton and tests."""

    def __init__(
        self,
        responder: Callable[[Sequence[ChatMessage]], str] | None = None,
        delay_seconds: float = 0.0,
        chunk_size: int = 4,
    ) -> None:
        self._responder = responder
        self._delay_seconds = delay_seconds
        self._chunk_size = max(1, chunk_size)

    def _reply(self, messages: Sequence[ChatMessage]) -> str:
        if self._responder is not None:
            return self._responder(messages)
        last_user = next(
            (message for message in reversed(messages) if message.role == "user"), None
        )
        user_text = last_user.content if last_user is not None else ""
        return DEFAULT_SCRIPTED_REPLY_TEMPLATE.format(user_text=user_text)

    def _chunks(self, text: str) -> list[str]:
        size = self._chunk_size
        return [text[i : i + size] for i in range(0, len(text), size)] or [""]

    async def stream(
        self,
        messages: Sequence[ChatMessage],
        endpoint: ModelEndpoint,
        tools: Sequence[ToolSpec] = (),
        tool_choice: ToolChoice | None = None,
    ) -> AsyncIterator[ChatChunk]:
        if tool_choice is not None:
            tool_choice.validate_for(tools)
        for piece in self._chunks(self._reply(messages)):
            if self._delay_seconds > 0:
                await asyncio.sleep(self._delay_seconds)
            yield ChatChunk(delta=piece)

    async def complete(
        self,
        messages: Sequence[ChatMessage],
        endpoint: ModelEndpoint,
        tools: Sequence[ToolSpec] = (),
        tool_choice: ToolChoice | None = None,
    ) -> ChatResponse:
        if tool_choice is not None:
            tool_choice.validate_for(tools)
        return ChatResponse(content=self._reply(messages), model=endpoint.model)

    async def check_connectivity(self, endpoint: ModelEndpoint) -> None:
        return None

    async def aclose(self) -> None:
        return None


class ScriptedEmbeddingProvider:
    """Deterministic hash-based embeddings for tests and the scripted mode."""

    def __init__(self, dimension: int = 1024) -> None:
        self._dimension = dimension

    def _vector(self, text: str) -> tuple[float, ...]:
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        values: list[float] = []
        counter = 0
        while len(values) < self._dimension:
            block = hashlib.sha256(digest + counter.to_bytes(4, "big")).digest()
            values.extend((byte / 127.5) - 1.0 for byte in block)
            counter += 1
        vector = values[: self._dimension]
        norm = math.sqrt(sum(value * value for value in vector)) or 1.0
        return tuple(value / norm for value in vector)

    async def embed(
        self, texts: Sequence[str], endpoint: ModelEndpoint
    ) -> EmbeddingResponse:
        return EmbeddingResponse(
            vectors=tuple(self._vector(text) for text in texts),
            model=endpoint.model,
        )

    async def check_connectivity(self, endpoint: ModelEndpoint) -> None:
        return None

    async def aclose(self) -> None:
        return None
