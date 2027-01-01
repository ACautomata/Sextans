from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.runnables.config import var_child_runnable_config
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import Field, PrivateAttr
from sextans.llm.provider import (
    DEFAULT_SCRIPTED_REPLY_TEMPLATE,
    ChatChunk,
    ChatMessage,
    ChatModel,
    ToolCall,
    ToolCallId,
    ToolChoice,
    ToolSpec,
)
from sextans.llm.provider.provider import ProviderObservationError

from runtime.app.goal_budget import GoalAccount
from runtime.app.metrics import RuntimeMetrics
from runtime.app.presentation.model import (
    PRESENTATION_CLASSIFIER_MARKER,
    PRESENTATION_FILTER_MARKER,
)
from runtime.app.review.model import REVIEW_CLASSIFIER_MARKER


class ScriptedChatModel(BaseChatModel):
    """Deterministic fake chat model used by the walking skeleton and tests."""

    responder: Callable[[list[BaseMessage]], str] | None = None
    delay_seconds: float = 0.0
    chunk_size: int = 4

    @property
    def _llm_type(self) -> str:
        return "scripted-fake"

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> ScriptedChatModel:
        return self

    def _reply(self, messages: list[BaseMessage]) -> str:
        if self.responder is not None:
            return self.responder(messages)
        if any(
            isinstance(message, SystemMessage) and REVIEW_CLASSIFIER_MARKER in str(message.content)
            for message in messages
        ):
            return '{"decision": "allow", "reason": "常规查询，符合当前任务范围"}'
        if any(
            isinstance(message, SystemMessage)
            and PRESENTATION_FILTER_MARKER in str(message.content)
            for message in messages
        ):
            return "no"
        if any(
            isinstance(message, SystemMessage)
            and PRESENTATION_CLASSIFIER_MARKER in str(message.content)
            for message in messages
        ):
            return '{"decision": "allow", "reason": "界面展示符合当前任务范围"}'
        last_human = next((m for m in reversed(messages) if isinstance(m, HumanMessage)), None)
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
    _observed_interactions: list[Any] = PrivateAttr(default_factory=list)

    @property
    def observed_interactions(self) -> tuple[Any, ...]:
        return tuple(self._observed_interactions)

    def drain_observed_interactions(self) -> tuple[Any, ...]:
        observations = self.observed_interactions
        self._observed_interactions.clear()
        return observations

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
                part.get("text", "") if isinstance(part, dict) else str(part) for part in content
            )
        return str(content)

    def bind_tools(
        self,
        tools: Sequence[Any],
        *,
        tool_choice: str | None = None,
        **kwargs: Any,
    ) -> Any:
        raw_tools = [convert_to_openai_tool(tool) for tool in tools]
        choice = self._tool_choice_for(tool_choice, self._tool_specs(raw_tools))
        bound_kwargs = dict(kwargs)
        if choice is not None:
            bound_kwargs["tool_choice"] = choice
        return self.bind(tools=raw_tools, **bound_kwargs)

    @staticmethod
    def _tool_choice_for(raw: Any, tools: tuple[ToolSpec, ...]) -> ToolChoice | None:
        if raw is None:
            return None
        return ToolChoice.from_value(raw).validate_for(tools)

    @staticmethod
    def _tool_specs(raw_tools: Any) -> tuple[ToolSpec, ...]:
        if not isinstance(raw_tools, Sequence) or isinstance(raw_tools, (str, bytes)):
            return ()
        specs: list[ToolSpec] = []
        for tool in raw_tools:
            if not isinstance(tool, dict):
                continue
            function = tool.get("function") if tool.get("type") == "function" else tool
            if not isinstance(function, dict):
                continue
            name = function.get("name")
            if not isinstance(name, str) or not name:
                continue
            description = function.get("description")
            parameters = function.get("parameters")
            specs.append(
                ToolSpec(
                    name=name,
                    description=description if isinstance(description, str) else "",
                    parameters=(
                        parameters
                        if isinstance(parameters, dict)
                        else {"type": "object", "properties": {}}
                    ),
                )
            )
        return tuple(specs)

    @staticmethod
    def _fallback_tool_call_id(message: AIMessage, index: int) -> str:
        anchor = message.id or hashlib.sha256(
            json.dumps(
                {
                    "content": LangChainChatModel._text_of(message),
                    "calls": message.tool_calls,
                },
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ).encode("utf-8")
        ).hexdigest()
        return f"call-{anchor}-{index + 1}"

    @classmethod
    def _provider_tool_calls(cls, message: AIMessage) -> tuple[ToolCall, ...]:
        calls: list[ToolCall] = []
        for index, call in enumerate(message.tool_calls):
            name = call.get("name")
            if not isinstance(name, str) or not name:
                continue
            args = call.get("args")
            provided_id = ToolCallId.parse(call.get("id"))
            calls.append(
                ToolCall(
                    id=(
                        provided_id.value
                        if provided_id is not None
                        else cls._fallback_tool_call_id(message, index)
                    ),
                    name=name,
                    arguments=json.dumps(
                        args if isinstance(args, dict) else {}, ensure_ascii=False
                    ),
                )
            )
        return tuple(calls)

    @classmethod
    def _to_provider_messages(cls, messages: list[BaseMessage]) -> list[ChatMessage]:
        roles = {"human": "user", "ai": "assistant", "system": "system", "tool": "tool"}
        converted: list[ChatMessage] = []
        for message in messages:
            role = roles.get(message.type, message.type)
            if isinstance(message, ToolMessage):
                converted.append(
                    ChatMessage(
                        role=role,
                        content=cls._text_of(message),
                        name=message.name,
                        tool_call_id=message.tool_call_id,
                    )
                )
            elif isinstance(message, AIMessage):
                converted.append(
                    ChatMessage(
                        role=role,
                        content=cls._text_of(message),
                        tool_calls=cls._provider_tool_calls(message),
                    )
                )
            else:
                converted.append(ChatMessage(role=role, content=cls._text_of(message)))
        return converted

    @staticmethod
    def _ai_tool_calls(tool_calls: Sequence[ToolCall]) -> list[dict[str, Any]]:
        calls: list[dict[str, Any]] = []
        for call in tool_calls:
            try:
                parsed = json.loads(call.arguments) if call.arguments.strip() else {}
            except (TypeError, ValueError):
                parsed = {}
            calls.append(
                {
                    "name": call.name,
                    "args": parsed if isinstance(parsed, dict) else {},
                    "id": ToolCallId.for_value(call.id).value,
                }
            )
        return calls

    @staticmethod
    def _message_chunk(chunk: ChatChunk) -> AIMessageChunk | None:
        tool_call_chunks = [
            {
                "name": call.name,
                "args": call.arguments,
                "id": ToolCallId.for_value(call.id).value,
                "index": index,
                "type": "tool_call_chunk",
            }
            for index, call in enumerate(chunk.tool_calls)
        ]
        if not chunk.delta and not tool_call_chunks:
            return None
        return AIMessageChunk(content=chunk.delta, tool_call_chunks=tool_call_chunks)

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        raise RuntimeError("LangChainChatModel only supports async invocation")

    def _record_observation(self, observation: Any) -> None:
        self._observed_interactions.append(observation)

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        tools = self._tool_specs(kwargs.get("tools"))
        choice = self._tool_choice_for(kwargs.get("tool_choice"), tools)
        async with GoalAccount.invocation() as charge:
            try:
                response, observations = await self._chat_model.complete_observed(
                    self._to_provider_messages(messages),
                    tools=tools,
                    tool_choice=choice,
                )
                charge.record(response.usage)
                self._observed_interactions.extend(observations)
            except ProviderObservationError as exc:
                self._observed_interactions.extend(exc.interactions)
                raise exc.cause from exc
        usage = response.usage
        RuntimeMetrics.record_llm_tokens(
            model=self.model_name,
            purpose=self._chat_model.purpose.value,
            prompt_tokens=usage.prompt_tokens if usage else None,
            completion_tokens=usage.completion_tokens if usage else None,
        )
        additional_kwargs: dict[str, Any] = {}
        if observations:
            additional_kwargs["raw_observations"] = [item.to_payload() for item in observations]
        return ChatResult(
            generations=[
                ChatGeneration(
                    message=AIMessage(
                        content=response.content,
                        tool_calls=self._ai_tool_calls(response.tool_calls),
                        response_metadata={"model_name": response.model},
                        additional_kwargs=additional_kwargs,
                    )
                )
            ]
        )

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        usage = None
        tools = self._tool_specs(kwargs.get("tools"))
        choice = self._tool_choice_for(kwargs.get("tool_choice"), tools)
        async with GoalAccount.invocation() as charge:
            async for event in self._chat_model.stream_observed(
                self._to_provider_messages(messages),
                tools=tools,
                tool_choice=choice,
            ):
                if not isinstance(event, ChatChunk):
                    self._record_observation(event)
                    continue
                chunk = event
                if chunk.usage is not None:
                    usage = chunk.usage
                    charge.record(usage)
                message_chunk = self._message_chunk(chunk)
                if message_chunk is not None:
                    yield ChatGenerationChunk(message=message_chunk)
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
    turn_builder: Callable[[list[BaseMessage], int, str], AIMessage] | None = None

    @property
    def _llm_type(self) -> str:
        return "scripted-tool-fake"

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> ScriptedToolModel:
        return self

    @staticmethod
    def _with_resolved_tool_call_ids(message: AIMessage) -> AIMessage:
        if not message.tool_calls:
            return message
        if all(ToolCallId.parse(call.get("id")) is not None for call in message.tool_calls):
            return message
        resolved = [
            {**call, "id": ToolCallId.for_value(call.get("id")).value}
            for call in message.tool_calls
        ]
        return message.model_copy(update={"tool_calls": resolved})

    def _turn_for(self, messages: list[BaseMessage]) -> AIMessage:
        index = sum(1 for message in messages if isinstance(message, AIMessage))
        if self.turn_builder is not None:
            config = var_child_runnable_config.get() or {}
            session_id = str((config.get("configurable") or {}).get("thread_id", ""))
            message = self.turn_builder(messages, index, session_id)
        elif index < len(self.turns):
            message = self.turns[index]
        else:
            message = AIMessage(content="（脚本结束）")
        return self._with_resolved_tool_call_ids(message)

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
                    "id": call["id"],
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
                part.get("text", "") if isinstance(part, dict) else str(part) for part in content
            )
        return str(content)
