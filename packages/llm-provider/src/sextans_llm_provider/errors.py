from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from sextans_llm_provider.config import ModelPurpose


@dataclass(frozen=True)
class ConnectivityCheck:
    """Outcome of probing one configured model endpoint."""

    purpose: ModelPurpose
    model: str
    base_url: str
    ok: bool
    detail: str


class ProviderError(RuntimeError):
    """Base error for LLM provider failures."""


class ProviderUnavailableError(ProviderError):
    """The configured endpoint could not be reached or rejected the request."""


class ProviderResponseError(ProviderError):
    """The endpoint answered with a payload the provider could not interpret."""


class ProviderStartupError(ProviderError):
    """One or more configured endpoints failed startup connectivity validation."""

    def __init__(self, failures: Sequence[ConnectivityCheck]) -> None:
        self.failures = tuple(failures)
        lines = "\n".join(
            f"- {failure.purpose.value} (model={failure.model}, "
            f"base_url={failure.base_url}): {failure.detail}"
            for failure in self.failures
        )
        super().__init__(f"LLM provider startup validation failed:\n{lines}")
