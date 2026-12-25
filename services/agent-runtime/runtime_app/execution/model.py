from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sextans_contracts import ArtifactCreatedData, ToolCallStatus, ToolResultEnvelope


@dataclass(frozen=True)
class ToolExecution:
    """Outcome of one tool invocation, emitted after concurrent execution completes."""

    status: ToolCallStatus
    payload: Any
    error: dict[str, Any] | None
    duration_ms: int
    artifact_id: str | None = None
    artifact_event: ArtifactCreatedData | None = None
    attempts: tuple[dict[str, Any], ...] = ()
    envelope: ToolResultEnvelope | None = None
    transport_payload: dict[str, Any] | None = None

    @property
    def accepts_operation(self) -> bool:
        """True when a successful result only accepted an asynchronous operation."""
        return (
            self.status == ToolCallStatus.SUCCESS
            and isinstance(self.payload, dict)
            and self.payload.get("pending") is True
            and isinstance(self.payload.get("operation_id"), str)
        )
