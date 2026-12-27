from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError, field_validator
from sextans.contracts.version import SCHEMA_VERSION

STAGE_ORDER = ("molecule", "formulation", "material")
MAX_HANDOFF_DEPTH = 3


class HandoffStatus(StrEnum):
    DRAFT = "draft"
    CONFIRMED = "confirmed"
    FAILED = "failed"


class StageTransitionPolicy:
    """Forward-only stage transitions and depth limits for handoffs."""

    def next_stage(self, stage: str) -> str | None:
        if stage not in STAGE_ORDER:
            return None
        index = STAGE_ORDER.index(stage)
        if index >= len(STAGE_ORDER) - 1:
            return None
        return STAGE_ORDER[index + 1]

    def can_handoff(self, stage: str, depth: int) -> bool:
        return self.next_stage(stage) is not None and depth + 1 < MAX_HANDOFF_DEPTH

    def validate_transition(self, from_stage: str, to_stage: str, depth: int) -> None:
        expected = self.next_stage(from_stage)
        if expected is None:
            raise ValueError(f"stage {from_stage} has no handoff target")
        if to_stage != expected:
            raise ValueError(f"handoff must go forward from {from_stage} to {expected}")
        if depth + 1 >= MAX_HANDOFF_DEPTH:
            raise ValueError("maximum handoff depth exceeded")


StageChain = StageTransitionPolicy()


class HandoffCandidate(BaseModel):
    molecule_id: str
    smiles: str = ""
    name: str = ""
    properties: dict[str, Any] = Field(default_factory=dict)
    rank: int = 0
    rationale: str = ""


class MoleculeFormulationPayload(BaseModel):
    """Typed payload for molecule screening -> formulation screening."""

    candidates: list[HandoffCandidate] = Field(default_factory=list)
    criteria: dict[str, Any] = Field(default_factory=dict)
    evidence_refs: list[str] = Field(default_factory=list)


class FormulationComponent(BaseModel):
    name: str
    role: str = ""
    ratio: float | str = 0


class FormulationSpec(BaseModel):
    components: list[FormulationComponent] = Field(default_factory=list)
    process_params: dict[str, Any] = Field(default_factory=dict)


class FormulationMaterialPayload(BaseModel):
    """Typed payload for formulation screening -> experiment material writing."""

    formulation: FormulationSpec = Field(default_factory=FormulationSpec)
    validation_report: dict[str, Any] = Field(default_factory=dict)
    evidence_refs: list[str] = Field(default_factory=list)


class HandoffPayloadRules:
    """Validates and normalizes typed payloads for a stage transition."""

    def validate(self, from_stage: str, to_stage: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("handoff payload must be an object")
        if from_stage == "molecule" and to_stage == "formulation":
            model: type[BaseModel] = MoleculeFormulationPayload
        elif from_stage == "formulation" and to_stage == "material":
            model = FormulationMaterialPayload
        else:
            raise ValueError(f"unsupported handoff transition: {from_stage} -> {to_stage}")
        try:
            return model.model_validate(payload).model_dump(mode="json")
        except ValidationError as exc:
            raise ValueError(f"invalid handoff payload: {exc}") from exc


HandoffPayloadValidator = HandoffPayloadRules()


class HandoffDraftContextReport(BaseModel):
    """Information-loss report for the conversation context fed to a handoff draft.

    ``total_messages`` counts the non-system conversation messages considered.
    Each message is classified exactly once: included verbatim
    (``included_messages``), represented by a compressed excerpt in the
    middle-conversation digest (``summarized_messages``), or left out
    (``dropped_messages``). The three counts always add up to
    ``total_messages``. ``truncated_messages`` counts included messages whose
    text was cut to fit the draft token budget. ``max_tokens`` is the draft
    input token budget that was applied. The report carries counts and budget
    only, never upstream message content.
    """

    total_messages: int = 0
    included_messages: int = 0
    summarized_messages: int = 0
    dropped_messages: int = 0
    truncated_messages: int = 0
    max_tokens: int = 0

    @property
    def has_information_loss(self) -> bool:
        return (
            self.summarized_messages > 0
            or self.dropped_messages > 0
            or self.truncated_messages > 0
        )


class HandoffDocument(BaseModel):
    """Contract shape of a handoff document shared by control plane and runtime."""

    schema_version: str = SCHEMA_VERSION
    handoff_id: str
    from_session_id: str
    to_session_id: str | None = None
    from_stage: str
    to_stage: str
    instruction: str = ""
    prompt: str
    payload: dict[str, Any] = Field(default_factory=dict)
    artifact_refs: list[str] = Field(default_factory=list)
    suggested_skills: list[str] = Field(default_factory=list)
    redaction_notes: list[str] = Field(default_factory=list)
    context_report: HandoffDraftContextReport = Field(default_factory=HandoffDraftContextReport)
    status: HandoffStatus = HandoffStatus.DRAFT
    created_by: str | None = None
    created_at: datetime | None = None
    confirmed_at: datetime | None = None
    idempotency_key: str | None = None

    @field_validator("from_stage", "to_stage")
    @classmethod
    def _known_stage(cls, value: str) -> str:
        if value not in STAGE_ORDER:
            raise ValueError(f"unknown stage: {value}")
        return value


class HandoffDraftRequest(BaseModel):
    """Control plane -> runtime request to draft a handoff document on the session thread."""

    session_id: str
    tenant_id: str
    user_id: str
    instruction: str = ""
    request_id: str


class HandoffDraft(BaseModel):
    """Structured output of the runtime handoff_draft node."""

    schema_version: str = SCHEMA_VERSION
    from_stage: str
    to_stage: str
    instruction: str = ""
    prompt: str
    payload: dict[str, Any] = Field(default_factory=dict)
    artifact_refs: list[str] = Field(default_factory=list)
    suggested_skills: list[str] = Field(default_factory=list)
    redaction_notes: list[str] = Field(default_factory=list)
    context_report: HandoffDraftContextReport = Field(default_factory=HandoffDraftContextReport)


class HandoffConfirmedEvent(BaseModel):
    """Outbox payload published to Redis Streams for runtime initialization."""

    schema_version: str = SCHEMA_VERSION
    handoff_id: str
    from_session_id: str
    to_session_id: str
    tenant_id: str
    user_id: str
    stage: Literal["molecule", "formulation", "material"]
    instruction: str = ""
    prompt: str
    payload: dict[str, Any] = Field(default_factory=dict)
    artifact_refs: list[str] = Field(default_factory=list)
    suggested_skills: list[str] = Field(default_factory=list)
    review_mode: str = "auto"
    request_id: str = ""


class HandoffDraftOutput(BaseModel):
    """LLM structured output schema for the handoff_draft node."""

    prompt: str
    payload: dict[str, Any] = Field(default_factory=dict)
    artifact_refs: list[str] = Field(default_factory=list)
    suggested_skills: list[str] = Field(default_factory=list)
    redaction_notes: list[str] = Field(default_factory=list)


__all__ = [
    "MAX_HANDOFF_DEPTH",
    "STAGE_ORDER",
    "FormulationComponent",
    "FormulationMaterialPayload",
    "FormulationSpec",
    "HandoffCandidate",
    "HandoffConfirmedEvent",
    "HandoffDocument",
    "HandoffDraft",
    "HandoffDraftContextReport",
    "HandoffDraftOutput",
    "HandoffDraftRequest",
    "HandoffPayloadValidator",
    "HandoffStatus",
    "MoleculeFormulationPayload",
    "StageChain",
]
