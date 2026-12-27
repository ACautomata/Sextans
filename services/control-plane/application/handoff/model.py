from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any
from uuid import UUID

from sextans.common import Uuid7
from sextans.contracts import (
    SCHEMA_VERSION,
    HandoffPayloadValidator,
    HandoffStatus,
    StageChain,
)

HANDOFF_STATUSES = ("draft", "confirmed", "failed")
STAGE_LABELS = {
    "molecule": "分子筛查",
    "formulation": "配方筛查",
    "material": "实验材料编写",
}


class HandoffError(Exception):
    pass


class HandoffNotFound(HandoffError):
    pass


class InvalidHandoffInput(HandoffError):
    pass


class HandoffNotAllowed(HandoffError):
    pass


class HandoffImmutable(HandoffError):
    pass


class HandoffDraftUnavailable(HandoffError):
    pass


class HandoffInitializationNotRetryable(HandoffError):
    pass


@dataclass(frozen=True)
class HandoffDocument:
    id: UUID
    tenant_id: UUID
    from_session_id: UUID
    from_stage: str
    to_stage: str
    instruction: str
    prompt: str
    payload: dict[str, Any]
    artifact_refs: list[str]
    suggested_skills: list[str]
    redaction_notes: list[str]
    status: str
    created_by: UUID | None
    created_at: datetime
    to_session_id: UUID | None = None
    confirmed_at: datetime | None = None
    idempotency_key: str | None = None
    context_report: dict[str, Any] = field(default_factory=dict)
    schema_version: str = SCHEMA_VERSION

    def __post_init__(self) -> None:
        if not self.schema_version:
            raise InvalidHandoffInput("handoff schema_version is required")
        if self.status not in HANDOFF_STATUSES:
            raise InvalidHandoffInput(f"unknown handoff status: {self.status}")
        if not self.prompt.strip():
            raise InvalidHandoffInput("handoff prompt is required")

    @classmethod
    def create_draft(
        cls,
        *,
        tenant_id: UUID,
        from_session_id: UUID,
        from_stage: str,
        to_stage: str,
        depth: int,
        instruction: str,
        prompt: str,
        payload: dict[str, Any],
        artifact_refs: list[str],
        suggested_skills: list[str],
        redaction_notes: list[str],
        created_by: UUID,
        now: datetime,
        context_report: dict[str, Any] | None = None,
    ) -> HandoffDocument:
        try:
            StageChain.validate_transition(from_stage, to_stage, depth)
            normalized = HandoffPayloadValidator.validate(from_stage, to_stage, payload)
        except ValueError as exc:
            raise InvalidHandoffInput(str(exc)) from exc
        if not prompt.strip():
            raise InvalidHandoffInput("handoff prompt is required")
        return cls(
            id=Uuid7.new(),
            tenant_id=tenant_id,
            from_session_id=from_session_id,
            from_stage=from_stage,
            to_stage=to_stage,
            instruction=instruction.strip(),
            prompt=prompt.strip(),
            payload=normalized,
            artifact_refs=cls.normalize_artifact_refs(artifact_refs),
            suggested_skills=list(dict.fromkeys(suggested_skills)),
            redaction_notes=list(redaction_notes),
            context_report=dict(context_report or {}),
            status=HandoffStatus.DRAFT.value,
            created_by=created_by,
            created_at=now,
        )

    @staticmethod
    def normalize_artifact_refs(refs: list[str]) -> list[str]:
        normalized: list[str] = []
        for ref in refs:
            try:
                value = str(UUID(str(ref)))
            except ValueError as exc:
                raise InvalidHandoffInput(f"invalid artifact reference: {ref}") from exc
            if value not in normalized:
                normalized.append(value)
        return normalized

    @staticmethod
    def downstream_title(parent_title: str | None, to_stage: str) -> str:
        base = (parent_title or "新会话").strip() or "新会话"
        label = STAGE_LABELS.get(to_stage, to_stage)
        return f"{base} · {label}"

    @property
    def is_confirmed(self) -> bool:
        return self.status == HandoffStatus.CONFIRMED.value

    def apply_edits(
        self,
        *,
        prompt: str | None,
        payload: dict[str, Any] | None,
        artifact_refs: list[str] | None,
        suggested_skills: list[str] | None,
    ) -> HandoffDocument:
        """User edits win: replace draft content without asking the LLM to rewrite it."""
        if self.is_confirmed:
            raise HandoffImmutable("confirmed handoff documents are immutable")
        new_prompt = self.prompt if prompt is None else prompt.strip()
        if not new_prompt:
            raise InvalidHandoffInput("handoff prompt is required")
        new_payload = self.payload if payload is None else payload
        try:
            normalized = HandoffPayloadValidator.validate(
                self.from_stage, self.to_stage, new_payload
            )
        except ValueError as exc:
            raise InvalidHandoffInput(str(exc)) from exc
        return replace(
            self,
            prompt=new_prompt,
            payload=normalized,
            artifact_refs=(
                self.artifact_refs
                if artifact_refs is None
                else self.normalize_artifact_refs(artifact_refs)
            ),
            suggested_skills=(
                self.suggested_skills
                if suggested_skills is None
                else list(dict.fromkeys(suggested_skills))
            ),
        )

    def confirm(
        self, *, to_session_id: UUID, idempotency_key: str, now: datetime
    ) -> HandoffDocument:
        if self.is_confirmed:
            raise HandoffImmutable("confirmed handoff documents are immutable")
        if self.status != HandoffStatus.DRAFT.value:
            raise HandoffNotAllowed(f"handoff is {self.status}")
        return replace(
            self,
            status=HandoffStatus.CONFIRMED.value,
            to_session_id=to_session_id,
            idempotency_key=idempotency_key,
            confirmed_at=now,
        )


@dataclass(frozen=True)
class OutboxEvent:
    id: UUID
    tenant_id: UUID
    aggregate_type: str
    aggregate_id: UUID
    event_type: str
    payload: dict[str, Any]
    created_at: datetime
    status: str = "pending"
    attempts: int = 0
    published_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.status not in {"pending", "published", "failed"}:
            raise ValueError(f"invalid outbox status: {self.status}")
        if self.attempts < 0:
            raise ValueError("outbox attempts must not be negative")

    @classmethod
    def create(
        cls,
        *,
        tenant_id: UUID,
        aggregate_type: str,
        aggregate_id: UUID,
        event_type: str,
        payload: dict[str, Any],
        now: datetime,
    ) -> OutboxEvent:
        return cls(
            id=Uuid7.new(),
            tenant_id=tenant_id,
            aggregate_type=aggregate_type,
            aggregate_id=aggregate_id,
            event_type=event_type,
            payload=payload,
            created_at=now,
        )
