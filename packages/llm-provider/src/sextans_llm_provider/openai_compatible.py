from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from typing import Any

import httpx

from sextans_llm_provider.config import ModelEndpoint
from sextans_llm_provider.errors import ProviderResponseError, ProviderUnavailableError
from sextans_llm_provider.messages import (
    ChatChunk,
    ChatMessage,
    ChatResponse,
    EmbeddingResponse,
    TokenUsage,
)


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
            raise ProviderUnavailableError(
                self._network_error_message(endpoint, url, exc)
            ) from exc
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
            raise ProviderUnavailableError(
                self._network_error_message(endpoint, url, exc)
            ) from exc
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
            raise ProviderUnavailableError(
                self._network_error_message(endpoint, url, exc)
            ) from exc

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
            payloads.append(payload)
        return payloads

    @staticmethod
    def _usage(payload: dict[str, Any]) -> TokenUsage | None:
        usage = payload.get("usage")
        if not isinstance(usage, dict):
            return None
        return TokenUsage(
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
        )

    def _parse_stream_chunk(self, data: str, endpoint: ModelEndpoint) -> ChatChunk | None:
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
        if choices:
            first = choices[0]
            delta = first.get("delta") or {}
            delta_text = delta.get("content") or ""
            finish_reason = first.get("finish_reason")
        usage = self._usage(payload)
        if not delta_text and finish_reason is None and usage is None:
            return None
        return ChatChunk(delta=delta_text, finish_reason=finish_reason, usage=usage)

    async def stream(
        self, messages: Sequence[ChatMessage], endpoint: ModelEndpoint
    ) -> AsyncIterator[ChatChunk]:
        url = endpoint.url("/chat/completions")
        payload = {
            "model": endpoint.model,
            "messages": self._message_payloads(messages),
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        async for line in self._http.stream_sse(
            endpoint, url, payload, endpoint.timeout_seconds
        ):
            stripped = line.strip()
            if not stripped or stripped.startswith(":") or not stripped.startswith("data:"):
                continue
            data = stripped[len("data:") :].strip()
            if data == "[DONE]":
                break
            chunk = self._parse_stream_chunk(data, endpoint)
            if chunk is not None:
                yield chunk

    async def complete(
        self, messages: Sequence[ChatMessage], endpoint: ModelEndpoint
    ) -> ChatResponse:
        url = endpoint.url("/chat/completions")
        payload = {
            "model": endpoint.model,
            "messages": self._message_payloads(messages),
            "stream": False,
        }
        data = await self._http.post_json(endpoint, url, payload, endpoint.timeout_seconds)
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ProviderResponseError(
                f"LLM endpoint {url} for purpose {endpoint.purpose.value} "
                f"(model={endpoint.model}) returned no choices"
            )
        message = choices[0].get("message") or {}
        content = message.get("content")
        if not isinstance(content, str):
            raise ProviderResponseError(
                f"LLM endpoint {url} for purpose {endpoint.purpose.value} "
                f"(model={endpoint.model}) returned no message content"
            )
        return ChatResponse(
            content=content,
            model=data.get("model") or endpoint.model,
            usage=self._usage(data),
        )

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

    async def embed(
        self, texts: Sequence[str], endpoint: ModelEndpoint
    ) -> EmbeddingResponse:
        return await self._embed(texts, endpoint, endpoint.timeout_seconds)

    async def check_connectivity(self, endpoint: ModelEndpoint) -> None:
        timeout = min(endpoint.timeout_seconds, endpoint.connectivity_timeout_seconds)
        await self._embed(["ping"], endpoint, timeout)

    async def aclose(self) -> None:
        await self._http.aclose()
