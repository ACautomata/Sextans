from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping
from typing import Any

from sextans.llm.provider.config import ModelEndpoint
from sextans.llm.provider.messages import ChatChunk, ChatResponse
from sextans.llm.provider.observed import ObservedCompletion, ObservedInteraction
from sextans.llm.provider.transport import ModelHttpClient


class ModelCompletionClient:
    """Runs one request/response model call with observed request, response and error."""

    def __init__(self, http: ModelHttpClient) -> None:
        self._http = http

    async def observed(
        self,
        endpoint: ModelEndpoint,
        url: str,
        payload: dict[str, Any],
        headers: Mapping[str, str],
        parse: Callable[[dict[str, Any]], ChatResponse],
    ) -> ObservedCompletion:
        observations = [ObservedInteraction.create("request", payload, model=endpoint.model)]
        try:
            data = await self._http.post_json(
                endpoint, url, payload, endpoint.timeout_seconds, headers
            )
            observations.append(
                ObservedInteraction.create("response", data, model=endpoint.model)
            )
            response = parse(data)
        except Exception as exc:
            observations.append(
                ObservedInteraction.create(
                    "error",
                    {"type": type(exc).__name__, "message": str(exc)},
                    model=endpoint.model,
                )
            )
            return ObservedCompletion(None, tuple(observations), exc)
        return ObservedCompletion(response, tuple(observations))

    async def complete(
        self,
        endpoint: ModelEndpoint,
        url: str,
        payload: dict[str, Any],
        headers: Mapping[str, str],
        parse: Callable[[dict[str, Any]], ChatResponse],
    ) -> ChatResponse:
        result = await self.observed(endpoint, url, payload, headers, parse)
        if result.error is not None:
            raise result.error
        assert result.response is not None
        return result.response

    async def chunks(
        self, observed: AsyncIterator[ObservedInteraction | ChatChunk]
    ) -> AsyncIterator[ChatChunk]:
        async for event in observed:
            if isinstance(event, ChatChunk):
                yield event
