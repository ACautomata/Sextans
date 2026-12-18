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
from pydantic import Field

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
        return (
            f"（演示回复）已收到你的消息：{user_text}\n\n"
            "这是脚本化假模型返回的流式回复，用于验证登录 → 发起会话 → 流式对话链路。"
        )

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
