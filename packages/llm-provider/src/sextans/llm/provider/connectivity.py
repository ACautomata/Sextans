from __future__ import annotations

from collections.abc import Mapping

from sextans.llm.provider.config import ModelEndpoint
from sextans.llm.provider.errors import ProviderUnavailableError
from sextans.llm.provider.transport import ModelHttpClient


class ModelConnectivityProbe:
    """Checks that a reachable endpoint serves the configured model."""

    def __init__(self, http: ModelHttpClient) -> None:
        self._http = http

    async def check(
        self, endpoint: ModelEndpoint, headers: Mapping[str, str]
    ) -> None:
        url = endpoint.url("/models")
        timeout = min(endpoint.timeout_seconds, endpoint.connectivity_timeout_seconds)
        data = await self._http.get_json(endpoint, url, timeout, headers)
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
