from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sextans.contracts.artifacts import RATIO_MAX, RATIO_MIN, ArtifactCard
from sextans.contracts.validation import ValidationReport
from sextans.contracts.version import SCHEMA_VERSION


class RuleSeverity(StrEnum):
    """Severity of a formulation rule: errors are hard constraints, warnings are advisory."""

    ERROR = "error"
    WARNING = "warning"


class FormulationComponentInput(BaseModel):
    """One component of a formulation: name, functional role and mass fraction ratio."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    role: str = Field(default="", max_length=50)
    ratio: float = Field(ge=RATIO_MIN, le=RATIO_MAX)


class ValidateFormulationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    components: list[FormulationComponentInput] = Field(min_length=1, max_length=50)
    process_params: dict[str, Any] = Field(default_factory=dict)
    name: str | None = Field(default=None, min_length=1, max_length=100)


class ValidationFinding(BaseModel):
    """Result of evaluating one formulation rule against a candidate formulation."""

    rule_key: str
    description: str
    category: str
    severity: RuleSeverity
    passed: bool
    message: str


class FormulationValidationReport(BaseModel):
    """Rule validation report: passed means no hard-constraint (error) rule failed."""

    passed: bool
    rules_checked: int = 0
    errors: int = 0
    warnings: int = 0
    findings: list[ValidationFinding] = Field(default_factory=list)


class FormulationCandidateRecord(BaseModel):
    """A candidate formulation with composition, ratios, process params and rule report."""

    name: str
    components: list[FormulationComponentInput] = Field(default_factory=list)
    process_params: dict[str, Any] = Field(default_factory=dict)
    validation_report: FormulationValidationReport
    rationale: str = ""


class FormulationCandidatesPayload(BaseModel):
    """Payload of the formulation_candidates ArtifactCard."""

    candidates: list[FormulationCandidateRecord] = Field(default_factory=list)


class ValidateFormulationOutput(BaseModel):
    """Result of validate_formulation; failing hard constraints is a normal ok:true result."""

    schema_version: str = SCHEMA_VERSION
    ok: Literal[True] = True
    passed: bool
    report: FormulationValidationReport
    validation: ValidationReport | None = None
    artifact_card: ArtifactCard | None = None
    summary: str


class ValidateAndPublishFormulationOutput(BaseModel):
    """One idempotent domain transaction; publication never trusts a submitted pass flag."""

    schema_version: str = SCHEMA_VERSION
    ok: Literal[True] = True
    operation_id: str
    validation: ValidationReport
    artifact_card: ArtifactCard | None = None
    summary: str


class FormulationSpecQuery(BaseModel):
    """Spec of a formulation used to find similar historical formulations."""

    model_config = ConfigDict(extra="forbid")

    components: list[FormulationComponentInput] = Field(default_factory=list, max_length=50)
    process_params: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _require_content(self) -> FormulationSpecQuery:
        if not self.components and not self.process_params:
            raise ValueError("spec 至少需要包含 components 或 process_params")
        return self


class FindSimilarFormulationsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    spec: FormulationSpecQuery


class SimilarFormulationRecord(BaseModel):
    formulation_id: str
    name: str
    components: list[FormulationComponentInput] = Field(default_factory=list)
    process_params: dict[str, Any] = Field(default_factory=dict)
    source: str | None = None
    similarity: float
    match_reason: str


class FindSimilarFormulationsOutput(BaseModel):
    """Search result; "no results" is a successful empty list, not an error."""

    schema_version: str = SCHEMA_VERSION
    ok: Literal[True] = True
    spec: FormulationSpecQuery
    items: list[SimilarFormulationRecord] = Field(default_factory=list)
    total: int = 0
    summary: str


__all__ = [
    "FindSimilarFormulationsInput",
    "FindSimilarFormulationsOutput",
    "FormulationCandidateRecord",
    "FormulationCandidatesPayload",
    "FormulationComponentInput",
    "FormulationSpecQuery",
    "FormulationValidationReport",
    "RuleSeverity",
    "SimilarFormulationRecord",
    "ValidateFormulationInput",
    "ValidateFormulationOutput",
    "ValidateAndPublishFormulationOutput",
    "ValidationFinding",
]
