from __future__ import annotations

from enum import StrEnum
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field

from sextans_contracts.validation import ArtifactValidationState, ValidationReport
from sextans_contracts.version import SCHEMA_VERSION


class ArtifactType(StrEnum):
    MOLECULE_CANDIDATES = "molecule_candidates"
    FORMULATION_CANDIDATES = "formulation_candidates"
    EVIDENCE_LIST = "evidence_list"
    EXPERIMENT_PLAN = "experiment_plan"


class ArtifactCreatedData(BaseModel):
    """Payload of artifact.created events; refs point to the persisted Artifact.id."""

    schema_version: str = SCHEMA_VERSION
    tenant_id: str
    artifact_id: str
    artifact_type: ArtifactType
    title: str
    summary: str
    payload: dict[str, Any] = Field(default_factory=dict)
    refs: list[str] = Field(default_factory=list)
    supersedes_artifact_id: UUID | None = None
    revision: int = Field(default=1, ge=1)
    tool_call_id: str | None = None
    validation_state: ArtifactValidationState = ArtifactValidationState.UNVERIFIED
    validation: ValidationReport | None = None


class ArtifactCard(BaseModel):
    """Unified artifact envelope rendered by the workbench by artifact_type."""

    schema_version: str = SCHEMA_VERSION
    artifact_type: ArtifactType
    title: str
    summary: str
    payload: dict[str, Any] = Field(default_factory=dict)
    refs: list[str] = Field(default_factory=list)
    supersedes_artifact_id: UUID | None = None
    revision: int = Field(default=1, ge=1)
    artifact_id: UUID | None = None
    validation: ValidationReport | None = None
    validation_state: ArtifactValidationState = ArtifactValidationState.UNVERIFIED


__all__ = ["ArtifactCard", "ArtifactCreatedData", "ArtifactType", "ArtifactValidationState"]
