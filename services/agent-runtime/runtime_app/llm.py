from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from pydantic import PrivateAttr
from sextans_llm_provider import (
    DEFAULT_SCRIPTED_REPLY_TEMPLATE,
    ChatMessage,
    ChatModel,
)


class ScriptedChatModel(BaseChatModel):
    """Deterministic fake chat model used by the walking skeleton and tests."""

    responder: Callable[[list[BaseMessage]], str] | None = None
    delay_seconds: float = 0.0
    chunk_size: int = 4

    @property
    def _llm_type(self) -> str:
        return "scripted-fake"

    def _reply(self, messages: list[BaseMessage]) -> str:
        if self.responder is not None:
            return self.responder(messages)
        last_human = next(
            (m for m in reversed(messages) if isinstance(m, HumanMessage)), None
        )
        user_text = last_human.text if last_human is not None else ""
        return DEFAULT_SCRIPTED_REPLY_TEMPLATE.format(user_text=user_text)

    def _chunks(self, text: str) -> list[str]:
        size = self.chunk_size
        return [text[i : i + size] for i in range(0, len(text), size)] or [""]

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        text = self._reply(messages)
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=text))])

    def _stream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> Iterator[ChatGenerationChunk]:
        for piece in self._chunks(self._reply(messages)):
            yield ChatGenerationChunk(message=AIMessageChunk(content=piece))

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        for piece in self._chunks(self._reply(messages)):
            if self.delay_seconds > 0:
                await asyncio.sleep(self.delay_seconds)
            yield ChatGenerationChunk(message=AIMessageChunk(content=piece))


class LangChainChatModel(BaseChatModel):
    """LangChain chat model adapter over the shared provider ChatModel."""

    _chat_model: ChatModel = PrivateAttr()

    def __init__(self, chat_model: ChatModel, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._chat_model = chat_model

    @property
    def _llm_type(self) -> str:
        return "sextans-provider"

    @property
    def model_name(self) -> str:
        return self._chat_model.model_name

    @staticmethod
    def _text_of(message: BaseMessage) -> str:
        content = message.content
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(
                part.get("text", "") if isinstance(part, dict) else str(part)
                for part in content
            )
        return str(content)

    @classmethod
    def _to_provider_messages(cls, messages: list[BaseMessage]) -> list[ChatMessage]:
        roles = {"human": "user", "ai": "assistant", "system": "system", "tool": "tool"}
        return [
            ChatMessage(
                role=roles.get(message.type, message.type),
                content=cls._text_of(message),
            )
            for message in messages
        ]

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        raise RuntimeError("LangChainChatModel only supports async invocation")

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        response = await self._chat_model.complete(self._to_provider_messages(messages))
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=response.content))])

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        async for chunk in self._chat_model.stream(self._to_provider_messages(messages)):
            if chunk.delta:
                yield ChatGenerationChunk(message=AIMessageChunk(content=chunk.delta))
