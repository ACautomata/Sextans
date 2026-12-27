from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from typing import Any

import httpx
from sextans.llm.provider.config import ModelEndpoint
from sextans.llm.provider.errors import ProviderResponseError, ProviderUnavailableError


class ModelHttpClient:
    """Shared HTTP transport for model protocol adapters, with consistent error mapping."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._client = httpx.AsyncClient(transport=transport)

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

    def _response_error_message(
        self, endpoint: ModelEndpoint, url: str, detail: str
    ) -> str:
        return (
            f"LLM endpoint {url} for purpose {endpoint.purpose.value} "
            f"(model={endpoint.model}) {detail}"
        )

    async def post_json(
        self,
        endpoint: ModelEndpoint,
        url: str,
        payload: dict[str, Any],
        timeout_seconds: float,
        headers: Mapping[str, str],
    ) -> dict[str, Any]:
        try:
            response = await self._client.post(
                url,
                json=payload,
                headers=dict(headers),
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
                self._response_error_message(endpoint, url, "returned a non-JSON body")
            ) from exc
        if not isinstance(data, dict):
            raise ProviderResponseError(
                self._response_error_message(endpoint, url, "returned an unexpected JSON payload")
            )
        return data

    async def get_json(
        self,
        endpoint: ModelEndpoint,
        url: str,
        timeout_seconds: float,
        headers: Mapping[str, str],
    ) -> dict[str, Any]:
        try:
            response = await self._client.get(
                url,
                headers=dict(headers),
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
                self._response_error_message(endpoint, url, "returned a non-JSON body")
            ) from exc
        if not isinstance(data, dict):
            raise ProviderResponseError(
                self._response_error_message(endpoint, url, "returned an unexpected JSON payload")
            )
        return data

    async def stream_sse(
        self,
        endpoint: ModelEndpoint,
        url: str,
        payload: dict[str, Any],
        timeout_seconds: float,
        headers: Mapping[str, str],
    ) -> AsyncIterator[str]:
        try:
            async with self._client.stream(
                "POST",
                url,
                json=payload,
                headers=dict(headers),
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
