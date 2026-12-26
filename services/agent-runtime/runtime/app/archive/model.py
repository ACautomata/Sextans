from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sextans.common import RawArchiveSerializer, RedactingFilter


class ArchiveUnavailable(RuntimeError):
    """The permanent trajectory cannot be persisted; execution must stop."""


@dataclass(frozen=True)
class ArchiveActor:
    tenant_id: str
    user_id: str
    session_id: str
    run_id: str
    role: str = "member"
    kind: str = "main_assistant"
    id: str = "main"


@dataclass(frozen=True)
class ArchiveDraft:
    """One immutable fact with its complete, pre-truncation payload."""

    id: UUID
    actor: ArchiveActor
    kind: str
    payload: Any
    payload_text: str
    payload_bytes: bytes
    sha256: str
    correlation_id: str | None = None
    causation_id: str | None = None
    references: tuple[UUID, ...] = ()

    def __post_init__(self) -> None:
        if (
            not self.kind
            or not self.actor.tenant_id
            or not self.actor.session_id
            or not self.actor.run_id
        ):
            raise ValueError("archive records require a kind, scope and run")

    @classmethod
    def create(
        cls,
        *,
        actor: ArchiveActor,
        kind: str,
        payload: Any,
        correlation_id: str | None = None,
        causation_id: str | None = None,
        references: tuple[UUID, ...] = (),
    ) -> ArchiveDraft:
        clean = RedactingFilter.redact_value(payload)
        serialized = RawArchiveSerializer.serialize(clean)
        return cls(
            id=uuid4(),
            actor=actor,
            kind=kind,
            payload=clean,
            payload_text=serialized.text,
            payload_bytes=serialized.data,
            sha256=serialized.sha256,
            correlation_id=correlation_id,
            causation_id=causation_id,
            references=references,
        )


@dataclass(frozen=True)
class ArchiveAppendResult:
    record_id: UUID
    sequence: int
    sha256: str


@dataclass(frozen=True)
class ArchiveRecord:
    id: UUID
    sequence: int
    actor: ArchiveActor
    kind: str
    payload: Any
    payload_text: str
    sha256: str
    integrity: str
    source: str
    created_at: datetime
    references: tuple[UUID, ...] = ()
