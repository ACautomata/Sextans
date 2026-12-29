from __future__ import annotations

import json
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from pydantic import Field


class ScriptedCompactionModel(BaseChatModel):
    """Single scripted chat model shared by compaction run-seam tests."""

    turns: list[AIMessage] = Field(default_factory=list)
    seen: list[list[BaseMessage]] = Field(default_factory=list)
    default_reply: str = "已收到"
    reply_id_prefix: str = "ai-reply"
    derived_reader: bool = False
    call_tool: bool = True
    prompts_seen: int = 0
    last_context: str = ""

    @property
    def _llm_type(self) -> str:
        return "scripted-compaction-model"

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self

    def _next_message(self, messages: list[BaseMessage]) -> AIMessage:
        self.seen.append(list(messages))
        self.prompts_seen += 1
        if self.derived_reader:
            return self._derived_reader_message(messages)
        if self.turns:
            return self.turns.pop(0)
        return AIMessage(
            content=self.default_reply,
            id=f"{self.reply_id_prefix}-{self.prompts_seen}",
        )

    def _derived_reader_message(self, messages: list[BaseMessage]) -> AIMessage:
        if self.call_tool and self.prompts_seen <= 2:
            batch = self.prompts_seen
            return AIMessage(
                content="",
                id=f"reader-call-{batch}",
                tool_calls=[
                    {
                        "name": "search_compounds",
                        "args": {"query": f"batch-{batch}"},
                        "id": f"call-buried-{batch}",
                    }
                ],
            )
        derived = [
            str(m.content)
            for m in messages
            if m.additional_kwargs.get("derived_context") is True
        ]
        if derived:
            self.last_context = derived[0]
            return AIMessage(
                content=derived[0], id=f"reader-answer-{self.prompts_seen}"
            )
        return AIMessage(
            content="尚未压缩", id=f"reader-plain-{self.prompts_seen}"
        )

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        message = self._next_message(messages)
        return ChatResult(generations=[ChatGeneration(message=message)])

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        message = self._next_message(messages)
        if message.tool_calls:
            for index, call in enumerate(message.tool_calls):
                yield ChatGenerationChunk(
                    message=AIMessageChunk(
                        content="",
                        tool_call_chunks=[
                            {
                                "name": call["name"],
                                "args": json.dumps(call["args"], ensure_ascii=False),
                                "id": call["id"],
                                "index": index,
                                "type": "tool_call_chunk",
                            }
                        ],
                    )
                )
            return
        yield ChatGenerationChunk(
            message=AIMessageChunk(content=str(message.content), id=message.id)
        )
