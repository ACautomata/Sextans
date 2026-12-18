from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    BaseMessage,
    HumanMessage,
    SystemMessage,
)
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from pydantic import Field, PrivateAttr
from sextans_llm_provider import (
    DEFAULT_SCRIPTED_REPLY_TEMPLATE,
    ChatMessage,
    ChatModel,
)

from runtime_app.metrics import RuntimeMetrics
from runtime_app.review.model import REVIEW_CLASSIFIER_MARKER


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
        if any(
            isinstance(message, SystemMessage)
            and REVIEW_CLASSIFIER_MARKER in str(message.content)
            for message in messages
        ):
            return '{"decision": "allow", "reason": "常规查询，符合当前任务范围"}'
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
        usage = response.usage
        RuntimeMetrics.record_llm_tokens(
            model=self.model_name,
            purpose=self._chat_model.purpose.value,
            prompt_tokens=usage.prompt_tokens if usage else None,
            completion_tokens=usage.completion_tokens if usage else None,
        )
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=response.content))])

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        usage = None
        async for chunk in self._chat_model.stream(self._to_provider_messages(messages)):
            if chunk.usage is not None:
                usage = chunk.usage
            if chunk.delta:
                yield ChatGenerationChunk(message=AIMessageChunk(content=chunk.delta))
        if usage is not None:
            RuntimeMetrics.record_llm_tokens(
                model=self.model_name,
                purpose=self._chat_model.purpose.value,
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
            )


class ScriptedToolModel(BaseChatModel):
    """Scripted fake model that emits a fixed sequence of AI messages (text or tool calls)."""

    turns: list[AIMessage] = Field(default_factory=list)
    delay_seconds: float = 0.0
    chunk_size: int = 4

    @property
    def _llm_type(self) -> str:
        return "scripted-tool-fake"

    def _turn_for(self, messages: list[BaseMessage]) -> AIMessage:
        index = sum(1 for message in messages if isinstance(message, AIMessage))
        if index < len(self.turns):
            return self.turns[index]
        return AIMessage(content="（脚本结束）")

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
        return ChatResult(generations=[ChatGeneration(message=self._turn_for(messages))])

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        message = self._turn_for(messages)
        if message.tool_calls:
            chunks = [
                {
                    "name": call["name"],
                    "args": json.dumps(call.get("args") or {}, ensure_ascii=False),
                    "id": call.get("id") or f"call-{index}",
                    "index": index,
                    "type": "tool_call_chunk",
                }
                for index, call in enumerate(message.tool_calls)
            ]
            yield ChatGenerationChunk(message=AIMessageChunk(content="", tool_call_chunks=chunks))
            return
        for piece in self._chunks(self._text_of(message.content)):
            if self.delay_seconds > 0:
                await asyncio.sleep(self.delay_seconds)
            yield ChatGenerationChunk(message=AIMessageChunk(content=piece))

    @staticmethod
    def _text_of(content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(
                part.get("text", "") if isinstance(part, dict) else str(part)
                for part in content
            )
        return str(content)
