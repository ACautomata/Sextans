from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from typing import Any

import httpx
from sextans.llm.provider.config import ModelEndpoint
from sextans.llm.provider.errors import ProviderResponseError, ProviderUnavailableError
from sextans.llm.provider.messages import (
    ChatChunk,
    ChatMessage,
    ChatResponse,
    TokenUsage,
    ToolCall,
    ToolSpec,
)
from sextans.llm.provider.observed import ObservedCompletion, ObservedInteraction
from sextans.llm.provider.openai_compatible import ToolCallAccumulator
from sextans.llm.provider.transport import ModelHttpClient

ANTHROPIC_VERSION = "2023-06-01"
ANTHROPIC_DEFAULT_MAX_TOKENS = 4096


class AnthropicChatProvider:
    """Chat completions over the Anthropic Messages API (`/v1/messages`)."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._http = ModelHttpClient(transport)

    @staticmethod
    def _headers(endpoint: ModelEndpoint) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "anthropic-version": ANTHROPIC_VERSION,
        }
        if endpoint.api_key:
            headers["x-api-key"] = endpoint.api_key
        return headers

    @staticmethod
    def _tool_input(arguments: str) -> dict[str, Any]:
        try:
            parsed = json.loads(arguments) if arguments.strip() else {}
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    @classmethod
    def _messages_payload(
        cls, messages: Sequence[ChatMessage]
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
                            "input": cls._tool_input(call.arguments),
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

    @staticmethod
    def _usage(raw: Any) -> TokenUsage | None:
        if not isinstance(raw, dict):
            return None
        return TokenUsage(
            prompt_tokens=raw.get("input_tokens"),
            completion_tokens=raw.get("output_tokens"),
        )

    @staticmethod
    def _parse_content(content: list[Any]) -> tuple[str, tuple[ToolCall, ...]]:
        texts: list[str] = []
        calls: list[ToolCall] = []
        for index, block in enumerate(content):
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
                call_id = block.get("id") or f"call-{index + 1}"
                raw_input = block.get("input")
                arguments = (
                    json.dumps(raw_input, ensure_ascii=False)
                    if isinstance(raw_input, dict)
                    else "{}"
                )
                calls.append(ToolCall(id=str(call_id), name=name, arguments=arguments))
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
    def _assemble_tool_calls(
        pending: dict[int, ToolCallAccumulator],
    ) -> tuple[ToolCall, ...]:
        calls: list[ToolCall] = []
        for index in sorted(pending):
            call = pending[index].to_tool_call(index)
            if call is not None:
                calls.append(call)
        return tuple(calls)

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

    async def observed_stream(
        self,
        messages: Sequence[ChatMessage],
        endpoint: ModelEndpoint,
        tools: Sequence[ToolSpec] = (),
    ) -> AsyncIterator[ObservedInteraction | ChatChunk]:
        url = endpoint.url("/messages")
        anthropic_messages, system = self._messages_payload(messages)
        payload: dict[str, Any] = {
            "model": endpoint.model,
            "max_tokens": ANTHROPIC_DEFAULT_MAX_TOKENS,
            "messages": anthropic_messages,
            "stream": True,
        }
        if system is not None:
            payload["system"] = system
        if tools:
            payload["tools"] = self._tools_payload(tools)
        yield ObservedInteraction.create("request", payload, model=endpoint.model)
        input_tokens: int | None = None
        output_tokens: int | None = None
        finish_reason: str | None = None
        pending: dict[int, ToolCallAccumulator] = {}
        try:
            async for line in self._http.stream_sse(
                endpoint, url, payload, endpoint.timeout_seconds, self._headers(endpoint)
            ):
                stripped = line.strip()
                if not stripped or stripped.startswith(":") or not stripped.startswith("data:"):
                    continue
                data = stripped[len("data:") :].strip()
                if data == "[DONE]":
                    break
                try:
                    raw_event = json.loads(data)
                except json.JSONDecodeError as exc:
                    raise ProviderResponseError(
                        f"LLM endpoint for purpose {endpoint.purpose.value} "
                        f"(model={endpoint.model}) sent a malformed stream event: {data[:200]}"
                    ) from exc
                if not isinstance(raw_event, dict):
                    raise ProviderResponseError(
                        f"LLM endpoint for purpose {endpoint.purpose.value} "
                        f"(model={endpoint.model}) sent an unexpected stream event"
                    )
                yield ObservedInteraction.create("response", raw_event, model=endpoint.model)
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
                        partial = delta.get("partial_json")
                        slot = pending.get(index) if isinstance(index, int) else None
                        if slot is not None and isinstance(partial, str):
                            slot.arguments += partial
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
                        tool_calls=self._assemble_tool_calls(pending),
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
                tool_calls=self._assemble_tool_calls(pending),
            )

    async def stream(
        self,
        messages: Sequence[ChatMessage],
        endpoint: ModelEndpoint,
        tools: Sequence[ToolSpec] = (),
    ) -> AsyncIterator[ChatChunk]:
        async for observation in self.observed_stream(messages, endpoint, tools):
            if isinstance(observation, ChatChunk):
                yield observation

    async def observed_complete(
        self,
        messages: Sequence[ChatMessage],
        endpoint: ModelEndpoint,
        tools: Sequence[ToolSpec] = (),
    ) -> ObservedCompletion:
        url = endpoint.url("/messages")
        anthropic_messages, system = self._messages_payload(messages)
        payload: dict[str, Any] = {
            "model": endpoint.model,
            "max_tokens": ANTHROPIC_DEFAULT_MAX_TOKENS,
            "messages": anthropic_messages,
            "stream": False,
        }
        if system is not None:
            payload["system"] = system
        if tools:
            payload["tools"] = self._tools_payload(tools)
        observations = [ObservedInteraction.create("request", payload, model=endpoint.model)]
        try:
            data = await self._http.post_json(
                endpoint, url, payload, endpoint.timeout_seconds, self._headers(endpoint)
            )
            observations.append(ObservedInteraction.create("response", data, model=endpoint.model))
            content = data.get("content")
            if not isinstance(content, list):
                raise ProviderResponseError(
                    f"LLM endpoint {url} for purpose {endpoint.purpose.value} "
                    f"(model={endpoint.model}) returned no content"
                )
            text, tool_calls = self._parse_content(content)
            response = ChatResponse(
                content=text,
                model=data.get("model") or endpoint.model,
                usage=self._usage(data.get("usage")),
                tool_calls=tool_calls,
            )
        except Exception as exc:
            observations.append(
                ObservedInteraction.create(
                    "error", {"type": type(exc).__name__, "message": str(exc)}, model=endpoint.model
                )
            )
            return ObservedCompletion(None, tuple(observations), exc)
        return ObservedCompletion(response, tuple(observations))

    async def complete(
        self,
        messages: Sequence[ChatMessage],
        endpoint: ModelEndpoint,
        tools: Sequence[ToolSpec] = (),
    ) -> ChatResponse:
        result = await self.observed_complete(messages, endpoint, tools)
        if result.error is not None:
            raise result.error
        assert result.response is not None
        return result.response

    async def check_connectivity(self, endpoint: ModelEndpoint) -> None:
        url = endpoint.url("/models")
        timeout = min(endpoint.timeout_seconds, endpoint.connectivity_timeout_seconds)
        data = await self._http.get_json(endpoint, url, timeout, self._headers(endpoint))
        served = data.get("data")
        if isinstance(served, list):
            model_ids = [
                item.get("id") for item in served if isinstance(item, dict) and item.get("id")
            ]
            if endpoint.model not in model_ids:
                available = ", ".join(str(model_id) for model_id in model_ids) or "none"
                raise ProviderUnavailableError(
                    f"LLM endpoint {url} for purpose {endpoint.purpose.value} is reachable "
                    f"but model {endpoint.model!r} is not served (available: {available})"
                )

    async def aclose(self) -> None:
        await self._http.aclose()
