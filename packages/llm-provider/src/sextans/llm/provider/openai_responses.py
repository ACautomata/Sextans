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


class OpenAIResponsesChatProvider:
    """Chat completions over the OpenAI Responses API (`/v1/responses`)."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._http = ModelHttpClient(transport)

    @staticmethod
    def _headers(endpoint: ModelEndpoint) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if endpoint.api_key:
            headers["Authorization"] = f"Bearer {endpoint.api_key}"
        return headers

    @staticmethod
    def _usage(raw: Any) -> TokenUsage | None:
        if not isinstance(raw, dict):
            return None
        return TokenUsage(
            prompt_tokens=raw.get("input_tokens"),
            completion_tokens=raw.get("output_tokens"),
        )

    @staticmethod
    def _input_and_instructions(
        messages: Sequence[ChatMessage],
    ) -> tuple[list[dict[str, Any]], str | None]:
        instructions: list[str] = []
        items: list[dict[str, Any]] = []
        for message in messages:
            if message.role == "system":
                if message.content:
                    instructions.append(message.content)
                continue
            if message.role == "tool":
                items.append(
                    {
                        "type": "function_call_output",
                        "call_id": message.tool_call_id or "",
                        "output": message.content,
                    }
                )
                continue
            if message.role == "assistant":
                if message.content:
                    items.append({"role": "assistant", "content": message.content})
                for call in message.tool_calls:
                    items.append(
                        {
                            "type": "function_call",
                            "call_id": call.id,
                            "name": call.name,
                            "arguments": call.arguments,
                        }
                    )
                continue
            items.append({"role": message.role, "content": message.content})
        joined = "\n\n".join(instructions)
        return items, joined or None

    @staticmethod
    def _tools_payload(tools: Sequence[ToolSpec]) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.parameters,
            }
            for tool in tools
        ]

    @staticmethod
    def _item_key(item: dict[str, Any], output_index: Any) -> str:
        item_id = item.get("id")
        if isinstance(item_id, str) and item_id:
            return item_id
        if isinstance(output_index, int) and not isinstance(output_index, bool):
            return f"index:{output_index}"
        return ""

    @staticmethod
    def _arguments_text(arguments: Any) -> str:
        if isinstance(arguments, dict):
            return json.dumps(arguments, ensure_ascii=False)
        if isinstance(arguments, str):
            return arguments
        return ""

    def _register_tool_slot(
        self,
        pending: dict[str, ToolCallAccumulator],
        item: Any,
        output_index: Any,
    ) -> ToolCallAccumulator | None:
        if not isinstance(item, dict) or item.get("type") != "function_call":
            return None
        key = self._item_key(item, output_index)
        if not key:
            return None
        slot = pending.get(key)
        if slot is None:
            slot = ToolCallAccumulator()
            pending[key] = slot
        call_id = item.get("call_id") or item.get("id")
        if isinstance(call_id, str) and call_id and not slot.id:
            slot.id = call_id
        name = item.get("name")
        if isinstance(name, str) and name and not slot.name:
            slot.name = name
        arguments = self._arguments_text(item.get("arguments"))
        if arguments and not slot.arguments:
            slot.arguments = arguments
        return slot

    def _slot_for_event(
        self, pending: dict[str, ToolCallAccumulator], raw_event: dict[str, Any]
    ) -> ToolCallAccumulator | None:
        item_id = raw_event.get("item_id")
        if isinstance(item_id, str) and item_id:
            key = item_id
        else:
            key = self._item_key({}, raw_event.get("output_index"))
        if not key:
            return None
        slot = pending.get(key)
        if slot is None:
            slot = ToolCallAccumulator()
            pending[key] = slot
        return slot

    @staticmethod
    def _assemble_tool_calls(
        pending: dict[str, ToolCallAccumulator],
    ) -> tuple[ToolCall, ...]:
        calls: list[ToolCall] = []
        for index, slot in enumerate(pending.values()):
            call = slot.to_tool_call(index)
            if call is not None:
                calls.append(call)
        return tuple(calls)

    def _parse_output(self, output: Any) -> tuple[str, tuple[ToolCall, ...]]:
        if not isinstance(output, list):
            return "", ()
        texts: list[str] = []
        calls: list[ToolCall] = []
        for index, item in enumerate(output):
            if not isinstance(item, dict):
                continue
            if item.get("type") == "message":
                content = item.get("content")
                if not isinstance(content, list):
                    continue
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "output_text":
                        part_text = part.get("text")
                        if isinstance(part_text, str):
                            texts.append(part_text)
            elif item.get("type") == "function_call":
                name = item.get("name")
                if not isinstance(name, str) or not name:
                    continue
                call_id = item.get("call_id") or item.get("id") or f"call-{index + 1}"
                calls.append(
                    ToolCall(
                        id=str(call_id),
                        name=name,
                        arguments=self._arguments_text(item.get("arguments")) or "{}",
                    )
                )
        return "".join(texts), tuple(calls)

    @staticmethod
    def _stream_error_message(raw_event: dict[str, Any], endpoint: ModelEndpoint) -> str:
        error = raw_event.get("error")
        response_payload = raw_event.get("response")
        response_error = (
            response_payload.get("error") if isinstance(response_payload, dict) else None
        )
        detail = raw_event.get("message")
        for candidate in (error, response_error):
            if isinstance(candidate, dict) and isinstance(candidate.get("message"), str):
                detail = candidate["message"]
                break
        return (
            f"LLM endpoint for purpose {endpoint.purpose.value} "
            f"(model={endpoint.model}) reported a stream error: {detail or 'unknown error'}"
        )

    async def observed_stream(
        self,
        messages: Sequence[ChatMessage],
        endpoint: ModelEndpoint,
        tools: Sequence[ToolSpec] = (),
    ) -> AsyncIterator[ObservedInteraction | ChatChunk]:
        url = endpoint.url("/responses")
        items, instructions = self._input_and_instructions(messages)
        payload: dict[str, Any] = {
            "model": endpoint.model,
            "input": items,
            "stream": True,
        }
        if instructions is not None:
            payload["instructions"] = instructions
        if tools:
            payload["tools"] = self._tools_payload(tools)
        yield ObservedInteraction.create("request", payload, model=endpoint.model)
        pending: dict[str, ToolCallAccumulator] = {}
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
                if event_type == "response.output_text.delta":
                    delta = raw_event.get("delta")
                    if isinstance(delta, str) and delta:
                        yield ChatChunk(delta=delta)
                elif event_type in ("response.output_item.added", "response.output_item.done"):
                    self._register_tool_slot(
                        pending, raw_event.get("item"), raw_event.get("output_index")
                    )
                elif event_type == "response.function_call_arguments.delta":
                    slot = self._slot_for_event(pending, raw_event)
                    delta = raw_event.get("delta")
                    if slot is not None and isinstance(delta, str):
                        slot.arguments += delta
                elif event_type == "response.function_call_arguments.done":
                    slot = self._slot_for_event(pending, raw_event)
                    arguments = raw_event.get("arguments")
                    if slot is not None and isinstance(arguments, str):
                        slot.arguments = arguments
                elif event_type in ("response.completed", "response.incomplete"):
                    response_payload = raw_event.get("response")
                    response_dict = response_payload if isinstance(response_payload, dict) else {}
                    calls = self._assemble_tool_calls(pending)
                    if not calls:
                        _, output_calls = self._parse_output(response_dict.get("output"))
                        calls = output_calls
                    if event_type == "response.incomplete":
                        finish_reason = "length"
                    else:
                        finish_reason = "tool_calls" if calls else "stop"
                    yield ChatChunk(
                        delta="",
                        finish_reason=finish_reason,
                        usage=self._usage(response_dict.get("usage")),
                        tool_calls=calls,
                    )
                    pending.clear()
                elif event_type in ("response.failed", "error"):
                    raise ProviderResponseError(self._stream_error_message(raw_event, endpoint))
        except Exception as exc:
            yield ObservedInteraction.create(
                "error",
                {"type": type(exc).__name__, "message": str(exc)},
                model=endpoint.model,
            )
            raise
        if pending:
            yield ChatChunk(delta="", tool_calls=self._assemble_tool_calls(pending))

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
        url = endpoint.url("/responses")
        items, instructions = self._input_and_instructions(messages)
        payload: dict[str, Any] = {
            "model": endpoint.model,
            "input": items,
            "stream": False,
        }
        if instructions is not None:
            payload["instructions"] = instructions
        if tools:
            payload["tools"] = self._tools_payload(tools)
        observations = [ObservedInteraction.create("request", payload, model=endpoint.model)]
        try:
            data = await self._http.post_json(
                endpoint, url, payload, endpoint.timeout_seconds, self._headers(endpoint)
            )
            observations.append(ObservedInteraction.create("response", data, model=endpoint.model))
            output = data.get("output")
            if not isinstance(output, list):
                raise ProviderResponseError(
                    f"LLM endpoint {url} for purpose {endpoint.purpose.value} "
                    f"(model={endpoint.model}) returned no output"
                )
            content, tool_calls = self._parse_output(output)
            response = ChatResponse(
                content=content,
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
        data = await self._http.get_json(
            endpoint, url, timeout, self._headers(endpoint)
        )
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
