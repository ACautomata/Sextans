from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ValidationStatus(StrEnum):
    PASSED = "passed"
    PASSED_WITH_WARNINGS = "passed_with_warnings"
    FAILED = "failed"
    INDETERMINATE = "indeterminate"
    UNVERIFIED = "unverified"


class ArtifactValidationState(StrEnum):
    VERIFIED = "verified"
    FAILED = "failed"
    INDETERMINATE = "indeterminate"
    UNVERIFIED = "unverified"


class ValidationScope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    domain: str
    covered: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    required_inputs: list[str] = Field(default_factory=list)


class ValidationIssue(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    kind: Literal["violation", "warning", "indeterminate"]
    message: str
    input_ref: str
    rule_key: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)


class ValidationReport(BaseModel):
    """Public, archivable report bound to exactly one canonical input."""

    model_config = ConfigDict(extra="forbid")

    validation_id: str
    artifact_id: str | None = None
    domain: str
    status: ValidationStatus
    scope: ValidationScope
    input: dict[str, Any]
    input_hash: str
    rule_set_version: str
    implementation_version: str
    findings: list[dict[str, Any]] = Field(default_factory=list)
    violations: list[ValidationIssue] = Field(default_factory=list)
    warnings: list[ValidationIssue] = Field(default_factory=list)
    indeterminate: list[ValidationIssue] = Field(default_factory=list)

    passed: bool | None = None

    @model_validator(mode="after")
    def _consistent_pass_flag(self) -> ValidationReport:
        expected = self.status in {
            ValidationStatus.PASSED,
            ValidationStatus.PASSED_WITH_WARNINGS,
        }
        if self.passed is None:
            self.passed = expected
        elif self.passed is not expected:
            raise ValueError("passed 必须与确定性核验状态一致，不能单独伪造")
        return self

    @property
    def artifact_state(self) -> ArtifactValidationState:
        if self.status is ValidationStatus.FAILED:
            return ArtifactValidationState.FAILED
        if self.status is ValidationStatus.INDETERMINATE:
            return ArtifactValidationState.INDETERMINATE
        if self.status is ValidationStatus.UNVERIFIED:
            return ArtifactValidationState.UNVERIFIED
        return ArtifactValidationState.VERIFIED


__all__ = [
    "ArtifactValidationState",
    "ValidationIssue",
    "ValidationReport",
    "ValidationScope",
    "ValidationStatus",
]
