from __future__ import annotations

import json
from collections.abc import AsyncIterator, Mapping
from typing import Any

from sextans.llm.provider.config import ModelEndpoint
from sextans.llm.provider.errors import ProviderResponseError
from sextans.llm.provider.transport import ModelHttpClient


class SseEventStream:
    """Iterates ``data:`` payloads of one SSE response, skipping comments and blanks."""

    def __init__(
        self,
        http: ModelHttpClient,
        endpoint: ModelEndpoint,
        url: str,
        payload: dict[str, Any],
        headers: Mapping[str, str],
    ) -> None:
        self._http = http
        self._endpoint = endpoint
        self._url = url
        self._payload = payload
        self._headers = headers

    async def data(self) -> AsyncIterator[str]:
        async for line in self._http.stream_sse(
            self._endpoint,
            self._url,
            self._payload,
            self._endpoint.timeout_seconds,
            self._headers,
        ):
            stripped = line.strip()
            if not stripped or stripped.startswith(":") or not stripped.startswith("data:"):
                continue
            data = stripped[len("data:") :].strip()
            if data == "[DONE]":
                return
            yield data


class JsonEventDecoder:
    """Decodes one SSE data payload into a JSON object with protocol error mapping."""

    def __init__(self, endpoint: ModelEndpoint, label: str) -> None:
        self._endpoint = endpoint
        self._label = label

    def decode(self, data: str) -> dict[str, Any]:
        prefix = (
            f"LLM endpoint for purpose {self._endpoint.purpose.value} "
            f"(model={self._endpoint.model})"
        )
        try:
            payload = json.loads(data)
        except json.JSONDecodeError as exc:
            raise ProviderResponseError(
                f"{prefix} sent a malformed {self._label}: {data[:200]}"
            ) from exc
        if not isinstance(payload, dict):
            raise ProviderResponseError(f"{prefix} sent an unexpected {self._label}")
        return payload
