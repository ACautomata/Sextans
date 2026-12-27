from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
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
    EmbeddingResponse,
    TokenUsage,
    ToolCall,
    ToolCallId,
    ToolChoice,
    ToolSpec,
)
from sextans.llm.provider.observed import ObservedCompletion, ObservedInteraction
from sextans.llm.provider.sse import SseEventStream
from sextans.llm.provider.tool_calls import (
    ToolCallAccumulator,
    ToolCallArguments,
    ToolCallAssembly,
    ToolCallFragment,
)
from sextans.llm.provider.transport import ModelHttpClient
from sextans.llm.provider.usage import TokenUsageFields


@dataclass(frozen=True)
class StreamPiece:
    """One parsed SSE delta before tool-call fragments are merged."""

    delta: str = ""
    finish_reason: str | None = None
    usage: TokenUsage | None = None
    tool_call_fragments: tuple[ToolCallFragment, ...] = ()


# Backwards-compatible public alias: the transport is shared across protocols now.
OpenAICompatibleHttpClient = ModelHttpClient


class OpenAICompatibleChatProvider:
    """Chat completions over the OpenAI-compatible HTTP API (vLLM, etc.)."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._http = ModelHttpClient(transport)
        self._completion = ModelCompletionClient(self._http)
        self._probe = ModelConnectivityProbe(self._http)
        self._usage = TokenUsageFields("prompt_tokens", "completion_tokens")
        self._auth = BearerAuthHeaders()
        self._tool_arguments = ToolCallArguments()
        self._assembly = ToolCallAssembly()

    def _message_payloads(self, messages: Sequence[ChatMessage]) -> list[dict[str, Any]]:
        payloads: list[dict[str, Any]] = []
        for message in messages:
            payload: dict[str, Any] = {"role": message.role, "content": message.content}
            if message.name is not None:
                payload["name"] = message.name
            if message.tool_call_id is not None:
                payload["tool_call_id"] = message.tool_call_id
            if message.tool_calls:
                payload["tool_calls"] = [
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {"name": call.name, "arguments": call.arguments},
                    }
                    for call in message.tool_calls
                ]
            payloads.append(payload)
        return payloads

    @staticmethod
    def _tools_payload(tools: Sequence[ToolSpec]) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters,
                },
            }
            for tool in tools
        ]

    @staticmethod
    def _tool_choice_payload(choice: ToolChoice) -> str | dict[str, Any]:
        if choice.mode == "named":
            return {"type": "function", "function": {"name": choice.name}}
        return choice.mode

    def _parse_tool_calls(self, raw: Any) -> tuple[ToolCall, ...]:
        if not isinstance(raw, list):
            return ()
        calls: list[ToolCall] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            function = item.get("function") or {}
            name = function.get("name")
            if not isinstance(name, str) or not name:
                continue
            calls.append(
                ToolCall(
                    id=ToolCallId.for_value(item.get("id")).value,
                    name=name,
                    arguments=self._tool_arguments.text(function.get("arguments")) or "{}",
                )
            )
        return tuple(calls)

    def _parse_stream_piece(self, data: str, endpoint: ModelEndpoint) -> StreamPiece | None:
        try:
            payload = json.loads(data)
        except json.JSONDecodeError as exc:
            raise ProviderResponseError(
                f"LLM endpoint for purpose {endpoint.purpose.value} "
                f"(model={endpoint.model}) sent a malformed stream chunk: {data[:200]}"
            ) from exc
        choices = payload.get("choices") or []
        delta_text = ""
        finish_reason = None
        fragments: list[ToolCallFragment] = []
        if choices:
            first = choices[0]
            delta = first.get("delta") or {}
            delta_text = delta.get("content") or ""
            finish_reason = first.get("finish_reason")
            raw_tool_calls = delta.get("tool_calls")
            if isinstance(raw_tool_calls, list):
                for position, item in enumerate(raw_tool_calls):
                    if not isinstance(item, dict):
                        continue
                    function = item.get("function") or {}
                    raw_index = item.get("index")
                    call_id = item.get("id")
                    name = function.get("name")
                    fragments.append(
                        ToolCallFragment(
                            index=raw_index
                            if isinstance(raw_index, int) and not isinstance(raw_index, bool)
                            else position,
                            id=call_id if isinstance(call_id, str) and call_id else None,
                            name=name if isinstance(name, str) and name else None,
                            arguments=self._tool_arguments.text(function.get("arguments")),
                        )
                    )
        usage = self._usage.read(payload.get("usage"))
        if not delta_text and finish_reason is None and usage is None and not fragments:
            return None
        return StreamPiece(
            delta=delta_text,
            finish_reason=finish_reason,
            usage=usage,
            tool_call_fragments=tuple(fragments),
        )

    @staticmethod
    def _merge_tool_call_fragments(
        pending: dict[int, ToolCallAccumulator], fragments: Sequence[ToolCallFragment]
    ) -> None:
        for fragment in fragments:
            slot = pending.get(fragment.index)
            if slot is None:
                slot = ToolCallAccumulator()
                pending[fragment.index] = slot
            slot.merge(fragment)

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
        payload: dict[str, Any] = {
            "model": endpoint.model,
            "messages": self._message_payloads(messages),
            "max_tokens": endpoint.max_output_tokens,
            "stream": stream,
        }
        if stream:
            payload["stream_options"] = {"include_usage": True}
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
        url = endpoint.url("/chat/completions")
        payload = self._payload(
            messages, endpoint, tools, stream=True, tool_choice=tool_choice
        )
        yield ObservedInteraction.create("request", payload, model=endpoint.model)
        pending: dict[int, ToolCallAccumulator] = {}
        stream = SseEventStream(
            self._http, endpoint, url, payload, self._auth.headers(endpoint)
        )
        try:
            async for data in stream.data():
                try:
                    raw_chunk: Any = json.loads(data)
                except json.JSONDecodeError:
                    raw_chunk = data
                yield ObservedInteraction.create(
                    "response", raw_chunk, model=endpoint.model
                )
                piece = self._parse_stream_piece(data, endpoint)
                if piece is None:
                    continue
                self._merge_tool_call_fragments(pending, piece.tool_call_fragments)
                if piece.finish_reason is not None and pending:
                    yield ChatChunk(
                        delta=piece.delta,
                        finish_reason=piece.finish_reason,
                        usage=piece.usage,
                        tool_calls=self._assembly.by_index(pending),
                    )
                    pending.clear()
                    continue
                if piece.delta or piece.finish_reason is not None or piece.usage is not None:
                    yield ChatChunk(
                        delta=piece.delta,
                        finish_reason=piece.finish_reason,
                        usage=piece.usage,
                    )
        except Exception as exc:
            yield ObservedInteraction.create(
                "error",
                {"type": type(exc).__name__, "message": str(exc)},
                model=endpoint.model,
            )
            raise
        if pending:
            yield ChatChunk(delta="", tool_calls=self._assembly.by_index(pending))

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
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ProviderResponseError(
                f"LLM endpoint {url} for purpose {endpoint.purpose.value} "
                f"(model={endpoint.model}) returned no choices"
            )
        message = choices[0].get("message") or {}
        tool_calls = self._parse_tool_calls(message.get("tool_calls"))
        content = message.get("content")
        if not isinstance(content, str):
            if content is None and tool_calls:
                content = ""
            else:
                raise ProviderResponseError(
                    f"LLM endpoint {url} for purpose {endpoint.purpose.value} "
                    f"(model={endpoint.model}) returned no message content"
                )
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
        url = endpoint.url("/chat/completions")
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
        url = endpoint.url("/chat/completions")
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


class OpenAICompatibleEmbeddingProvider:
    """Embeddings over the OpenAI-compatible `/v1/embeddings` API."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._http = ModelHttpClient(transport)
        self._auth = BearerAuthHeaders()

    async def _embed(
        self,
        texts: Sequence[str],
        endpoint: ModelEndpoint,
        timeout_seconds: float,
    ) -> EmbeddingResponse:
        if not texts:
            return EmbeddingResponse(vectors=(), model=endpoint.model)
        url = endpoint.url("/embeddings")
        payload = {"model": endpoint.model, "input": list(texts)}
        data = await self._http.post_json(
            endpoint, url, payload, timeout_seconds, self._auth.headers(endpoint)
        )
        items = data.get("data")
        if not isinstance(items, list):
            raise ProviderResponseError(
                f"LLM endpoint {url} for purpose {endpoint.purpose.value} "
                f"(model={endpoint.model}) returned no embedding data"
            )
        ordered = sorted(
            (item for item in items if isinstance(item, dict)),
            key=lambda item: item.get("index", 0),
        )
        if len(ordered) != len(texts):
            raise ProviderResponseError(
                f"LLM endpoint {url} for purpose {endpoint.purpose.value} "
                f"(model={endpoint.model}) returned {len(ordered)} embeddings, "
                f"expected {len(texts)} embeddings"
            )
        vectors: list[tuple[float, ...]] = []
        for item in ordered:
            embedding = item.get("embedding")
            if not isinstance(embedding, list) or not embedding:
                raise ProviderResponseError(
                    f"LLM endpoint {url} for purpose {endpoint.purpose.value} "
                    f"(model={endpoint.model}) returned an empty embedding"
                )
            vectors.append(tuple(float(value) for value in embedding))
        usage = data.get("usage")
        prompt_tokens = usage.get("prompt_tokens") if isinstance(usage, dict) else None
        return EmbeddingResponse(
            vectors=tuple(vectors),
            model=data.get("model") or endpoint.model,
            prompt_tokens=prompt_tokens,
        )

    async def embed(self, texts: Sequence[str], endpoint: ModelEndpoint) -> EmbeddingResponse:
        return await self._embed(texts, endpoint, endpoint.timeout_seconds)

    async def check_connectivity(self, endpoint: ModelEndpoint) -> None:
        timeout = min(endpoint.timeout_seconds, endpoint.connectivity_timeout_seconds)
        await self._embed(["ping"], endpoint, timeout)

    async def aclose(self) -> None:
        await self._http.aclose()
