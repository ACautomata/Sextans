from __future__ import annotations

from sextans.llm.provider.config import ModelEndpoint


class BearerAuthHeaders:
    """OpenAI-style JSON request headers with an optional bearer API key."""

    def headers(self, endpoint: ModelEndpoint) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if endpoint.api_key:
            headers["Authorization"] = f"Bearer {endpoint.api_key}"
        return headers


class AnthropicAuthHeaders:
    """Anthropic Messages headers carrying the API version and x-api-key."""

    def __init__(self, version: str) -> None:
        self._version = version

    def headers(self, endpoint: ModelEndpoint) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "anthropic-version": self._version,
        }
        if endpoint.api_key:
            headers["x-api-key"] = endpoint.api_key
        return headers
