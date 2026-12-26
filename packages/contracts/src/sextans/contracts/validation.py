from __future__ import annotations

import hashlib
import json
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
    artifact_payload_hash: str | None = None
    rule_set_version: str
    implementation_version: str
    findings: list[dict[str, Any]] = Field(default_factory=list)
    violations: list[ValidationIssue] = Field(default_factory=list)
    warnings: list[ValidationIssue] = Field(default_factory=list)
    indeterminate: list[ValidationIssue] = Field(default_factory=list)

    passed: bool | None = None

    def bind_artifact(self, artifact_id: Any, payload: dict[str, Any]) -> ValidationReport:
        """Attach a verified identity only after its complete payload is known."""
        return self.model_copy(
            update={
                "artifact_id": str(artifact_id),
                "artifact_payload_hash": self.canonical_hash(payload),
            }
        )

    @model_validator(mode="after")
    def _bind_verified_artifact_payload(self) -> ValidationReport:
        if self.passed is not None and not self.passed and self.artifact_id is not None:
            raise ValueError("失败或无法判定的探索记录不能绑定已核验产物身份")
        if self.artifact_id is not None and self.artifact_payload_hash is None:
            raise ValueError("已绑定产物的核验报告必须包含完整产物载荷哈希")
        return self

    def binds_payload(self, payload: dict[str, Any]) -> bool:
        return self.artifact_payload_hash == self.canonical_hash(payload)

    @staticmethod
    def canonical_hash(value: Any) -> str:
        canonical = json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
        return f"sha256:{hashlib.sha256(canonical).hexdigest()}"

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
