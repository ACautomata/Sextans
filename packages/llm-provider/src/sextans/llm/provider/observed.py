from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from sextans.common import RedactingFilter


@dataclass(frozen=True)
class ObservedInteraction:
    """A provider request, response or error exactly as exposed, after credential removal."""

    phase: Literal["request", "response", "error"]
    raw: Any
    attempt: int = 1
    model: str | None = None

    @classmethod
    def create(
        cls,
        phase: Literal["request", "response", "error"],
        raw: Any,
        *,
        attempt: int = 1,
        model: str | None = None,
    ) -> ObservedInteraction:
        return cls(
            phase=phase,
            raw=RedactingFilter.redact_value(raw),
            attempt=attempt,
            model=model,
        )

    def to_payload(self) -> dict[str, Any]:
        return {
            "phase": self.phase,
            "raw": self.raw,
            "attempt": self.attempt,
            "model": self.model,
        }


__all__ = ["ObservedInteraction"]


@dataclass(frozen=True)
class ObservedCompletion:
    response: Any | None
    interactions: tuple[ObservedInteraction, ...]
    error: Exception | None = None
