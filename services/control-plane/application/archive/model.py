from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sextans.common import RawArchiveSerializer, RedactingFilter


@dataclass(frozen=True)
class RawArchiveDraft:
    tenant_id: UUID
    user_id: UUID
    session_id: UUID
    run_id: str
    actor_kind: str
    role: str
    kind: str
    payload: Any
    payload_text: str
    payload_bytes: bytes
    sha256: str
    source: str
    now: datetime
    correlation_id: str | None = None
    causation_id: str | None = None
    references: tuple[UUID, ...] = ()
    actor_id: str = "main"

    def __post_init__(self) -> None:
        if not self.run_id or not self.kind:
            raise ValueError("archive run and kind are required")
        if self.source not in {"raw_runtime", "historical_checkpoint", "historical_message"}:
            raise ValueError("archive source is not declared")

    @classmethod
    def create(
        cls,
        *,
        tenant_id: UUID,
        user_id: UUID,
        session_id: UUID,
        run_id: str,
        actor_kind: str,
        role: str,
        kind: str,
        payload: Any,
        now: datetime,
        correlation_id: str | None = None,
        causation_id: str | None = None,
        references: tuple[UUID, ...] = (),
        source: str = "raw_runtime",
        actor_id: str = "main",
    ) -> RawArchiveDraft:
        clean = RedactingFilter.redact_value(payload)
        serialized = RawArchiveSerializer.serialize(clean)
        return cls(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            run_id=run_id,
            actor_kind=actor_kind,
            role=role,
            kind=kind,
            payload=clean,
            payload_text=serialized.text,
            payload_bytes=serialized.data,
            sha256=serialized.sha256,
            source=source,
            now=now,
            correlation_id=correlation_id,
            causation_id=causation_id,
            references=references,
            actor_id=actor_id,
        )

    @classmethod
    def historical(
        cls,
        *,
        tenant_id: UUID,
        user_id: UUID,
        session_id: UUID,
        run_id: str,
        kind: str,
        payload: Any,
        now: datetime,
    ) -> RawArchiveDraft:
        return cls.create(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            run_id=run_id,
            actor_kind="historical",
            role="unknown",
            kind=kind,
            payload=payload,
            now=now,
            source="historical_checkpoint",
        )


@dataclass(frozen=True)
class RawArchiveRecord:
    id: UUID
    tenant_id: UUID
    user_id: UUID
    session_id: UUID
    run_id: str
    sequence: int
    actor_kind: str
    role: str
    kind: str
    payload: Any
    payload_text: str
    sha256: str
    source: str
    integrity: str
    created_at: datetime
    correlation_id: str | None = None
    causation_id: str | None = None
    references: tuple[UUID, ...] = ()
    actor_id: str = "main"

    @property
    def integrity_verified(self) -> bool:
        return hashlib.sha256(self.payload_text.encode("utf-8")).hexdigest() == self.sha256

    @property
    def history_completeness(self) -> str:
        return "complete" if self.source == "raw_runtime" else "limited"


@dataclass(frozen=True)
class RawArchiveAnomaly:
    kind: str
    object_key: str | None = None
    record_id: UUID | None = None
    detail: str = ""


@dataclass(frozen=True)
class RawArchiveSearchBackfillReport:
    indexed: int
    skipped: int
    anomalies: tuple[RawArchiveAnomaly, ...] = ()


@dataclass(frozen=True)
class RawArchiveStatus:
    record_count: int
    archive: str
    prompt_trimmed: bool
    raw_missing: bool
    last_sequence: int | None
    anomaly_count: int = 0
    pending_count: int = 0
    limited_count: int = 0
    object_incomplete: bool = False
    historical_limited: bool = False


@dataclass(frozen=True)
class RawArchiveSearchCandidate:
    record_id: UUID
    tenant_id: UUID
    user_id: UUID
    session_id: UUID
    sequence: int
    actor_kind: str
    actor_id: str
    role: str
    kind: str
    object_key: str
    sha256: str
    byte_length: int
    created_at: datetime


@dataclass(frozen=True)
class RawArchiveSearchEntry:
    candidate: RawArchiveSearchCandidate
    content_text: str
    document_tokens: str

    @property
    def record_id(self) -> UUID:
        return self.candidate.record_id

    @property
    def tenant_id(self) -> UUID:
        return self.candidate.tenant_id

    @property
    def user_id(self) -> UUID:
        return self.candidate.user_id

    @property
    def session_id(self) -> UUID:
        return self.candidate.session_id

    @property
    def actor_kind(self) -> str:
        return self.candidate.actor_kind

    @property
    def actor_id(self) -> str:
        return self.candidate.actor_id

    @property
    def role(self) -> str:
        return self.candidate.role

    @property
    def kind(self) -> str:
        return self.candidate.kind

    @property
    def sequence(self) -> int:
        return self.candidate.sequence

    @property
    def sha256(self) -> str:
        return self.candidate.sha256

    @property
    def byte_length(self) -> int:
        return self.candidate.byte_length

    @property
    def created_at(self) -> datetime:
        return self.candidate.created_at
