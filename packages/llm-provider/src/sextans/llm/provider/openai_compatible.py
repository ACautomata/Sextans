from __future__ import annotations

import json
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import httpx
from sextans.llm.provider.config import ModelEndpoint
from sextans.llm.provider.errors import ProviderResponseError, ProviderUnavailableError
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


@dataclass(frozen=True)
class ToolCallFragment:
    """One streamed fragment of a tool call being assembled by index."""

    index: int
    id: str | None = None
    name: str | None = None
    arguments: str = ""


@dataclass
class ToolCallAccumulator:
    """Mutable slot that accumulates streamed fragments of one tool call by index."""

    id: str = ""
    name: str = ""
    arguments: str = ""
    generated_id: str = ""

    def merge(self, fragment: ToolCallFragment) -> None:
        if fragment.id and (not self.id or self.id == self.generated_id):
            self.id = fragment.id
            self.generated_id = ""
        if fragment.name and not self.name:
            self.name = fragment.name
        if fragment.arguments:
            self.arguments += fragment.arguments

    def to_tool_call(self, index: int) -> ToolCall | None:
        if not self.name:
            return None
        if not self.id:
            self.generated_id = self.generated_id or ToolCallId.generate().value
            self.id = self.generated_id
        return ToolCall(
            id=self.id,
            name=self.name,
            arguments=self.arguments or "{}",
        )


@dataclass(frozen=True)
class StreamPiece:
    """One parsed SSE delta before tool-call fragments are merged."""

    delta: str = ""
    finish_reason: str | None = None
    usage: TokenUsage | None = None
    tool_call_fragments: tuple[ToolCallFragment, ...] = ()


class OpenAICompatibleHttpClient:
    """Thin HTTP transport for OpenAI-compatible endpoints, with clear errors."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._client = httpx.AsyncClient(transport=transport)

    def _headers(self, endpoint: ModelEndpoint) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if endpoint.api_key:
            headers["Authorization"] = f"Bearer {endpoint.api_key}"
        return headers

    def _http_error_message(
        self, endpoint: ModelEndpoint, url: str, status_code: int, body: str
    ) -> str:
        snippet = body.strip().replace("\n", " ")[:300]
        return (
            f"LLM endpoint {url} for purpose {endpoint.purpose.value} "
            f"(model={endpoint.model}) returned HTTP {status_code}: {snippet}"
        )

    def _network_error_message(self, endpoint: ModelEndpoint, url: str, exc: Exception) -> str:
        return (
            f"LLM endpoint {url} for purpose {endpoint.purpose.value} "
            f"(model={endpoint.model}) is unreachable: {exc}"
        )

    async def post_json(
        self,
        endpoint: ModelEndpoint,
        url: str,
        payload: dict[str, Any],
        timeout_seconds: float,
    ) -> dict[str, Any]:
        try:
            response = await self._client.post(
                url,
                json=payload,
                headers=self._headers(endpoint),
                timeout=timeout_seconds,
            )
        except httpx.HTTPError as exc:
            raise ProviderUnavailableError(self._network_error_message(endpoint, url, exc)) from exc
        if response.status_code >= 400:
            raise ProviderUnavailableError(
                self._http_error_message(endpoint, url, response.status_code, response.text)
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise ProviderResponseError(
                f"LLM endpoint {url} for purpose {endpoint.purpose.value} "
                f"(model={endpoint.model}) returned a non-JSON body"
            ) from exc
        if not isinstance(data, dict):
            raise ProviderResponseError(
                f"LLM endpoint {url} for purpose {endpoint.purpose.value} "
                f"(model={endpoint.model}) returned an unexpected JSON payload"
            )
        return data

    async def get_json(
        self,
        endpoint: ModelEndpoint,
        url: str,
        timeout_seconds: float,
    ) -> dict[str, Any]:
        try:
            response = await self._client.get(
                url,
                headers=self._headers(endpoint),
                timeout=timeout_seconds,
            )
        except httpx.HTTPError as exc:
            raise ProviderUnavailableError(self._network_error_message(endpoint, url, exc)) from exc
        if response.status_code >= 400:
            raise ProviderUnavailableError(
                self._http_error_message(endpoint, url, response.status_code, response.text)
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise ProviderResponseError(
                f"LLM endpoint {url} for purpose {endpoint.purpose.value} "
                f"(model={endpoint.model}) returned a non-JSON body"
            ) from exc
        if not isinstance(data, dict):
            raise ProviderResponseError(
                f"LLM endpoint {url} for purpose {endpoint.purpose.value} "
                f"(model={endpoint.model}) returned an unexpected JSON payload"
            )
        return data

    async def stream_sse(
        self,
        endpoint: ModelEndpoint,
        url: str,
        payload: dict[str, Any],
        timeout_seconds: float,
    ) -> AsyncIterator[str]:
        try:
            async with self._client.stream(
                "POST",
                url,
                json=payload,
                headers=self._headers(endpoint),
                timeout=timeout_seconds,
            ) as response:
                if response.status_code >= 400:
                    body = (await response.aread()).decode("utf-8", errors="replace")
                    raise ProviderUnavailableError(
                        self._http_error_message(endpoint, url, response.status_code, body)
                    )
                async for line in response.aiter_lines():
                    yield line
        except httpx.HTTPError as exc:
            raise ProviderUnavailableError(self._network_error_message(endpoint, url, exc)) from exc

    async def aclose(self) -> None:
        await self._client.aclose()


class OpenAICompatibleChatProvider:
    """Chat completions over the OpenAI-compatible HTTP API (vLLM, etc.)."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._http = OpenAICompatibleHttpClient(transport)

    @staticmethod
    def _message_payloads(messages: Sequence[ChatMessage]) -> list[dict[str, Any]]:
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

    @staticmethod
    def _usage(payload: dict[str, Any]) -> TokenUsage | None:
        usage = payload.get("usage")
        if not isinstance(usage, dict):
            return None
        return TokenUsage(
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
        )

    @staticmethod
    def _arguments_text(arguments: Any) -> str:
        if isinstance(arguments, dict):
            return json.dumps(arguments, ensure_ascii=False)
        if isinstance(arguments, str):
            return arguments
        return ""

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
                    arguments=self._arguments_text(function.get("arguments")) or "{}",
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
                            arguments=self._arguments_text(function.get("arguments")),
                        )
                    )
        usage = self._usage(payload)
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

    @staticmethod
    def _assemble_tool_calls(
        pending: Mapping[int, ToolCallAccumulator],
    ) -> tuple[ToolCall, ...]:
        calls: list[ToolCall] = []
        for index, slot in sorted(pending.items()):
            call = slot.to_tool_call(index)
            if call is not None:
                calls.append(call)
        return tuple(calls)

    async def observed_stream(
        self,
        messages: Sequence[ChatMessage],
        endpoint: ModelEndpoint,
        tools: Sequence[ToolSpec] = (),
        tool_choice: ToolChoice | None = None,
    ) -> AsyncIterator[ObservedInteraction | ChatChunk]:
        url = endpoint.url("chat/completions")
        payload: dict[str, Any] = {
            "model": endpoint.model,
            "messages": self._message_payloads(messages),
            "max_tokens": endpoint.max_output_tokens,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        choice = tool_choice.validate_for(tools) if tool_choice is not None else None
        if tools:
            payload["tools"] = self._tools_payload(tools)
        if choice is not None:
            payload["tool_choice"] = self._tool_choice_payload(choice)
        yield ObservedInteraction.create("request", payload, model=endpoint.model)
        pending: dict[int, ToolCallAccumulator] = {}
        try:
            async for line in self._http.stream_sse(
                endpoint, url, payload, endpoint.timeout_seconds
            ):
                stripped = line.strip()
                if not stripped or stripped.startswith(":") or not stripped.startswith("data:"):
                    continue
                data = stripped[len("data:") :].strip()
                if data == "[DONE]":
                    break
                try:
                    raw_chunk = json.loads(data)
                except json.JSONDecodeError:
                    raw_chunk = data
                yield ObservedInteraction.create("response", raw_chunk, model=endpoint.model)
                piece = self._parse_stream_piece(data, endpoint)
                if piece is None:
                    continue
                self._merge_tool_call_fragments(pending, piece.tool_call_fragments)
                if piece.finish_reason is not None and pending:
                    yield ChatChunk(
                        delta=piece.delta,
                        finish_reason=piece.finish_reason,
                        usage=piece.usage,
                        tool_calls=self._assemble_tool_calls(pending),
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
            yield ChatChunk(delta="", tool_calls=self._assemble_tool_calls(pending))

    async def stream(
        self,
        messages: Sequence[ChatMessage],
        endpoint: ModelEndpoint,
        tools: Sequence[ToolSpec] = (),
        tool_choice: ToolChoice | None = None,
    ) -> AsyncIterator[ChatChunk]:
        async for observation in self.observed_stream(
            messages, endpoint, tools, tool_choice=tool_choice
        ):
            if isinstance(observation, ChatChunk):
                yield observation

    async def observed_complete(
        self,
        messages: Sequence[ChatMessage],
        endpoint: ModelEndpoint,
        tools: Sequence[ToolSpec] = (),
        tool_choice: ToolChoice | None = None,
    ) -> ObservedCompletion:
        url = endpoint.url("/chat/completions")
        payload: dict[str, Any] = {
            "model": endpoint.model,
            "messages": self._message_payloads(messages),
            "max_tokens": endpoint.max_output_tokens,
            "stream": False,
        }
        choice = tool_choice.validate_for(tools) if tool_choice is not None else None
        if tools:
            payload["tools"] = self._tools_payload(tools)
        if choice is not None:
            payload["tool_choice"] = self._tool_choice_payload(choice)
        observations = [ObservedInteraction.create("request", payload, model=endpoint.model)]
        try:
            data = await self._http.post_json(endpoint, url, payload, endpoint.timeout_seconds)
            observations.append(ObservedInteraction.create("response", data, model=endpoint.model))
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
            response = ChatResponse(
                content=content,
                model=data.get("model") or endpoint.model,
                usage=self._usage(data),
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
        tool_choice: ToolChoice | None = None,
    ) -> ChatResponse:
        result = await self.observed_complete(
            messages, endpoint, tools, tool_choice=tool_choice
        )
        if result.error is not None:
            raise result.error
        assert result.response is not None
        return result.response

    async def check_connectivity(self, endpoint: ModelEndpoint) -> None:
        url = endpoint.url("/models")
        timeout = min(endpoint.timeout_seconds, endpoint.connectivity_timeout_seconds)
        data = await self._http.get_json(endpoint, url, timeout)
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


class OpenAICompatibleEmbeddingProvider:
    """Embeddings over the OpenAI-compatible `/v1/embeddings` API."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._http = OpenAICompatibleHttpClient(transport)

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
        data = await self._http.post_json(endpoint, url, payload, timeout_seconds)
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
