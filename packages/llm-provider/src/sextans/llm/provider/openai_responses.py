from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from functools import partial
from typing import Any

import httpx
from sextans.llm.provider.completion import ModelCompletionClient
from sextans.llm.provider.config import ModelEndpoint
from sextans.llm.provider.connectivity import ModelConnectivityProbe
from sextans.llm.provider.errors import ProviderResponseError
from sextans.llm.provider.headers import BearerAuthHeaders
from sextans.llm.provider.messages import (
    ChatChunk,
    ChatMessage,
    ChatResponse,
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


class OpenAIResponsesChatProvider:
    """Chat completions over the OpenAI Responses API (`/v1/responses`)."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._http = ModelHttpClient(transport)
        self._completion = ModelCompletionClient(self._http)
        self._probe = ModelConnectivityProbe(self._http)
        self._usage = TokenUsageFields("input_tokens", "output_tokens")
        self._auth = BearerAuthHeaders()
        self._tool_arguments = ToolCallArguments()
        self._assembly = ToolCallAssembly()

    def _input_and_instructions(
        self, messages: Sequence[ChatMessage]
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
        arguments = self._tool_arguments.text(item.get("arguments"))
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

    def _parse_output(self, output: Any) -> tuple[str, tuple[ToolCall, ...]]:
        if not isinstance(output, list):
            return "", ()
        texts: list[str] = []
        calls: list[ToolCall] = []
        for item in output:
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
                call_id = item.get("call_id") or item.get("id")
                calls.append(
                    ToolCall(
                        id=ToolCallId.for_value(call_id).value,
                        name=name,
                        arguments=self._tool_arguments.text(item.get("arguments")) or "{}",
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

    @staticmethod
    def _tool_choice_payload(choice: ToolChoice) -> str | dict[str, Any]:
        if choice.mode == "named":
            return {"type": "function", "name": choice.name}
        return choice.mode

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
        items, instructions = self._input_and_instructions(messages)
        payload: dict[str, Any] = {
            "model": endpoint.model,
            "input": items,
            "stream": stream,
        }
        if instructions is not None:
            payload["instructions"] = instructions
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
        url = endpoint.url("/responses")
        payload = self._payload(
            messages, endpoint, tools, stream=True, tool_choice=tool_choice
        )
        yield ObservedInteraction.create("request", payload, model=endpoint.model)
        pending: dict[str, ToolCallAccumulator] = {}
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
                    response_dict = (
                        response_payload if isinstance(response_payload, dict) else {}
                    )
                    calls = self._assembly.in_order(pending)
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
                        usage=self._usage.read(response_dict.get("usage")),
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
            yield ChatChunk(delta="", tool_calls=self._assembly.in_order(pending))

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
        output = data.get("output")
        if not isinstance(output, list):
            raise ProviderResponseError(
                f"LLM endpoint {url} for purpose {endpoint.purpose.value} "
                f"(model={endpoint.model}) returned no output"
            )
        content, tool_calls = self._parse_output(output)
        return ChatResponse(
            content=content,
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
        url = endpoint.url("/responses")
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
        url = endpoint.url("/responses")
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
