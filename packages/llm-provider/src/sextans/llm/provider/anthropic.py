from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from functools import partial
from typing import Any

import httpx
from sextans.llm.provider.completion import ModelCompletionClient
from sextans.llm.provider.config import ModelEndpoint
from sextans.llm.provider.connectivity import ModelConnectivityProbe
from sextans.llm.provider.errors import ProviderResponseError
from sextans.llm.provider.headers import AnthropicAuthHeaders
from sextans.llm.provider.messages import (
    ChatChunk,
    ChatMessage,
    ChatResponse,
    TokenUsage,
    ToolCall,
    ToolCallId,
    ToolChoice,
    ToolSpec,
)
from sextans.llm.provider.observed import ObservedCompletion, ObservedInteraction
from sextans.llm.provider.sse import JsonEventDecoder, SseEventStream
from sextans.llm.provider.tool_calls import (
    ToolCallAccumulator,
    ToolCallArguments,
    ToolCallAssembly,
)
from sextans.llm.provider.transport import ModelHttpClient
from sextans.llm.provider.usage import TokenUsageFields

ANTHROPIC_VERSION = "2023-06-01"
ANTHROPIC_DEFAULT_MAX_TOKENS = 4096


class AnthropicChatProvider:
    """Chat completions over the Anthropic Messages API (`/v1/messages`)."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._http = ModelHttpClient(transport)
        self._completion = ModelCompletionClient(self._http)
        self._probe = ModelConnectivityProbe(self._http)
        self._usage = TokenUsageFields("input_tokens", "output_tokens")
        self._auth = AnthropicAuthHeaders(ANTHROPIC_VERSION)
        self._tool_arguments = ToolCallArguments()
        self._assembly = ToolCallAssembly()

    def _messages_payload(
        self, messages: Sequence[ChatMessage]
    ) -> tuple[list[dict[str, Any]], str | None]:
        systems: list[str] = []
        converted: list[dict[str, Any]] = []
        for message in messages:
            if message.role == "system":
                if message.content:
                    systems.append(message.content)
                continue
            if message.role == "assistant":
                blocks: list[dict[str, Any]] = []
                if message.content:
                    blocks.append({"type": "text", "text": message.content})
                for call in message.tool_calls:
                    blocks.append(
                        {
                            "type": "tool_use",
                            "id": call.id,
                            "name": call.name,
                            "input": self._tool_arguments.mapping(call.arguments),
                        }
                    )
                if blocks:
                    converted.append({"role": "assistant", "content": blocks})
                continue
            if message.role == "tool":
                block = {
                    "type": "tool_result",
                    "tool_use_id": message.tool_call_id or "",
                    "content": message.content,
                }
                if (
                    converted
                    and converted[-1]["role"] == "user"
                    and isinstance(converted[-1]["content"], list)
                ):
                    converted[-1]["content"].append(block)
                else:
                    converted.append({"role": "user", "content": [block]})
                continue
            converted.append({"role": "user", "content": message.content})
        joined = "\n\n".join(systems)
        return converted, joined or None

    def _parse_content(self, content: list[Any]) -> tuple[str, tuple[ToolCall, ...]]:
        texts: list[str] = []
        calls: list[ToolCall] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                text = block.get("text")
                if isinstance(text, str):
                    texts.append(text)
            elif block.get("type") == "tool_use":
                name = block.get("name")
                if not isinstance(name, str) or not name:
                    continue
                call_id = ToolCallId.for_value(block.get("id")).value
                raw_input = block.get("input")
                arguments = (
                    self._tool_arguments.text(raw_input)
                    if isinstance(raw_input, dict)
                    else "{}"
                )
                calls.append(ToolCall(id=call_id, name=name, arguments=arguments))
        return "".join(texts), tuple(calls)

    @staticmethod
    def _tools_payload(tools: Sequence[ToolSpec]) -> list[dict[str, Any]]:
        return [
            {
                "name": tool.name,
                "description": tool.description,
                "input_schema": tool.parameters,
            }
            for tool in tools
        ]

    @staticmethod
    def _finish_reason(stop_reason: str | None) -> str | None:
        mapping = {
            "end_turn": "stop",
            "stop_sequence": "stop",
            "tool_use": "tool_calls",
            "max_tokens": "length",
        }
        if stop_reason is None:
            return None
        return mapping.get(stop_reason, stop_reason)

    @staticmethod
    def _token_usage(
        input_tokens: int | None, output_tokens: int | None
    ) -> TokenUsage | None:
        if input_tokens is None and output_tokens is None:
            return None
        return TokenUsage(prompt_tokens=input_tokens, completion_tokens=output_tokens)

    @staticmethod
    def _tool_choice_payload(choice: ToolChoice) -> dict[str, Any]:
        if choice.mode == "named":
            return {"type": "tool", "name": choice.name}
        if choice.mode == "required":
            return {"type": "any"}
        return {"type": choice.mode}

    def _payload(
        self,
        messages: Sequence[ChatMessage],
        endpoint: ModelEndpoint,
        tools: Sequence[ToolSpec],
        *,
        stream: bool,
        tool_choice: ToolChoice | None = None,
    ) -> dict[str, Any]:
        choice = tool_choice.validate_for(tools) if tool_choice is not None else None
        anthropic_messages, system = self._messages_payload(messages)
        payload: dict[str, Any] = {
            "model": endpoint.model,
            "max_tokens": ANTHROPIC_DEFAULT_MAX_TOKENS,
            "messages": anthropic_messages,
            "stream": stream,
        }
        if system is not None:
            payload["system"] = system
        if tools:
            payload["tools"] = self._tools_payload(tools)
        if choice is not None:
            payload["tool_choice"] = self._tool_choice_payload(choice)
        return payload

    async def observed_stream(
        self,
        messages: Sequence[ChatMessage],
        endpoint: ModelEndpoint,
        tools: Sequence[ToolSpec] = (),
        tool_choice: ToolChoice | None = None,
    ) -> AsyncIterator[ObservedInteraction | ChatChunk]:
        url = endpoint.url("/messages")
        payload = self._payload(
            messages, endpoint, tools, stream=True, tool_choice=tool_choice
        )
        yield ObservedInteraction.create("request", payload, model=endpoint.model)
        input_tokens: int | None = None
        output_tokens: int | None = None
        finish_reason: str | None = None
        pending: dict[int, ToolCallAccumulator] = {}
        decoder = JsonEventDecoder(endpoint, "stream event")
        stream = SseEventStream(
            self._http, endpoint, url, payload, self._auth.headers(endpoint)
        )
        try:
            async for data in stream.data():
                raw_event = decoder.decode(data)
                yield ObservedInteraction.create(
                    "response", raw_event, model=endpoint.model
                )
                event_type = raw_event.get("type")
                if event_type == "message_start":
                    message_payload = raw_event.get("message")
                    if isinstance(message_payload, dict):
                        usage = message_payload.get("usage")
                        if isinstance(usage, dict):
                            input_tokens = usage.get("input_tokens", input_tokens)
                            output_tokens = usage.get("output_tokens", output_tokens)
                elif event_type == "content_block_start":
                    block = raw_event.get("content_block")
                    index = raw_event.get("index")
                    slot_index = index if isinstance(index, int) else 0
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        pending[slot_index] = ToolCallAccumulator(
                            id=str(block.get("id") or ""),
                            name=str(block.get("name") or ""),
                        )
                    elif isinstance(block, dict) and block.get("type") == "text":
                        text = block.get("text")
                        if isinstance(text, str) and text:
                            yield ChatChunk(delta=text)
                elif event_type == "content_block_delta":
                    delta = raw_event.get("delta")
                    index = raw_event.get("index")
                    if isinstance(delta, dict) and delta.get("type") == "text_delta":
                        text = delta.get("text")
                        if isinstance(text, str) and text:
                            yield ChatChunk(delta=text)
                    elif isinstance(delta, dict) and delta.get("type") == "input_json_delta":
                        partial_text = delta.get("partial_json")
                        slot = pending.get(index) if isinstance(index, int) else None
                        if slot is not None and isinstance(partial_text, str):
                            slot.arguments += partial_text
                elif event_type == "message_delta":
                    delta = raw_event.get("delta")
                    if isinstance(delta, dict) and isinstance(delta.get("stop_reason"), str):
                        finish_reason = self._finish_reason(delta["stop_reason"])
                    usage = raw_event.get("usage")
                    if isinstance(usage, dict):
                        output_tokens = usage.get("output_tokens", output_tokens)
                elif event_type == "message_stop":
                    yield ChatChunk(
                        delta="",
                        finish_reason=finish_reason,
                        usage=self._token_usage(input_tokens, output_tokens),
                        tool_calls=self._assembly.by_index(pending),
                    )
                    pending.clear()
                elif event_type == "error":
                    error = raw_event.get("error")
                    detail = error.get("message") if isinstance(error, dict) else None
                    raise ProviderResponseError(
                        f"LLM endpoint for purpose {endpoint.purpose.value} "
                        f"(model={endpoint.model}) reported a stream error: "
                        f"{detail or 'unknown error'}"
                    )
        except Exception as exc:
            yield ObservedInteraction.create(
                "error",
                {"type": type(exc).__name__, "message": str(exc)},
                model=endpoint.model,
            )
            raise
        if pending:
            yield ChatChunk(
                delta="",
                finish_reason=finish_reason,
                usage=self._token_usage(input_tokens, output_tokens),
                tool_calls=self._assembly.by_index(pending),
            )

    def stream(
        self,
        messages: Sequence[ChatMessage],
        endpoint: ModelEndpoint,
        tools: Sequence[ToolSpec] = (),
        tool_choice: ToolChoice | None = None,
    ) -> AsyncIterator[ChatChunk]:
        return self._completion.chunks(
            self.observed_stream(messages, endpoint, tools, tool_choice=tool_choice)
        )

    def _parse_completion(
        self, data: dict[str, Any], *, endpoint: ModelEndpoint, url: str
    ) -> ChatResponse:
        content = data.get("content")
        if not isinstance(content, list):
            raise ProviderResponseError(
                f"LLM endpoint {url} for purpose {endpoint.purpose.value} "
                f"(model={endpoint.model}) returned no content"
            )
        text, tool_calls = self._parse_content(content)
        return ChatResponse(
            content=text,
            model=data.get("model") or endpoint.model,
            usage=self._usage.read(data.get("usage")),
            tool_calls=tool_calls,
        )

    async def observed_complete(
        self,
        messages: Sequence[ChatMessage],
        endpoint: ModelEndpoint,
        tools: Sequence[ToolSpec] = (),
        tool_choice: ToolChoice | None = None,
    ) -> ObservedCompletion:
        url = endpoint.url("/messages")
        payload = self._payload(
            messages, endpoint, tools, stream=False, tool_choice=tool_choice
        )
        return await self._completion.observed(
            endpoint,
            url,
            payload,
            self._auth.headers(endpoint),
            partial(self._parse_completion, endpoint=endpoint, url=url),
        )

    async def complete(
        self,
        messages: Sequence[ChatMessage],
        endpoint: ModelEndpoint,
        tools: Sequence[ToolSpec] = (),
        tool_choice: ToolChoice | None = None,
    ) -> ChatResponse:
        url = endpoint.url("/messages")
        payload = self._payload(
            messages, endpoint, tools, stream=False, tool_choice=tool_choice
        )
        return await self._completion.complete(
            endpoint,
            url,
            payload,
            self._auth.headers(endpoint),
            partial(self._parse_completion, endpoint=endpoint, url=url),
        )

    async def check_connectivity(self, endpoint: ModelEndpoint) -> None:
        await self._probe.check(endpoint, self._auth.headers(endpoint))

    async def aclose(self) -> None:
        await self._http.aclose()
