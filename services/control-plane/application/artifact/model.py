from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any
from uuid import UUID

from sextans_common import Uuid7
from sextans_contracts import ArtifactValidationState, ValidationReport

ARTIFACT_TYPES = (
    "molecule_candidates",
    "formulation_candidates",
    "evidence_list",
    "experiment_plan",
)
ARTIFACT_STATUSES = ("pending_review", "approved", "rejected")
ARTIFACT_ACTIONS = ("confirm", "edit", "reject")


class ArtifactError(Exception):
    pass


class ArtifactNotFound(ArtifactError):
    pass


class InvalidArtifactInput(ArtifactError):
    pass


class UnsupportedArtifactType(ArtifactError):
    """Raised when an artifact type has no export renderer."""


class ExportNotFound(ArtifactError):
    """Raised when an artifact has not been exported in the requested format."""


class ArtifactPayloadRules:
    """Reject editable payloads whose numeric fields are invalid.

    Validation happens when an artifact is confirmed or edited and again before export,
    so negative ratios or durations can neither be approved nor silently dropped.
    """

    def validate(self, artifact_type: str, payload: dict[str, Any]) -> None:
        if artifact_type == "experiment_plan":
            self._validate_experiment_plan(payload)
        elif artifact_type == "formulation_candidates":
            self._validate_formulation_candidates(payload)

    def _validate_experiment_plan(self, payload: dict[str, Any]) -> None:
        for step in self.records_of(payload.get("steps"), "steps"):
            self._step_fields(step)
            duration = step.get("duration_min")
            if duration is not None:
                self._number(duration, "duration_min", minimum=0, whole=True)
        for material in self.records_of(payload.get("bill_of_materials"), "bill_of_materials"):
            ratio = material.get("ratio")
            if ratio is not None:
                self._number(ratio, "ratio", minimum=0, maximum=1)
            amount = material.get("amount")
            if amount is not None:
                self._number(amount, "amount", minimum=0)

    def _step_fields(self, step: dict[str, Any]) -> None:
        order = step.get("order")
        if order is not None:
            self._number(order, "order", minimum=1, whole=True)
        title = step.get("title")
        if not isinstance(title, str) or not title.strip():
            raise InvalidArtifactInput("steps.title is required")
        if not isinstance(step.get("description"), str):
            raise InvalidArtifactInput("steps.description must be a string")

    def _validate_formulation_candidates(self, payload: dict[str, Any]) -> None:
        for candidate in self.records_of(payload.get("candidates"), "candidates"):
            for component in self.records_of(candidate.get("components"), "components"):
                ratio = component.get("ratio")
                if ratio is not None:
                    self._number(ratio, "ratio", minimum=0, maximum=1)

    @staticmethod
    def records_of(value: Any, field: str) -> list[dict[str, Any]]:
        """Validate that an editable list field is a list of objects and return it."""
        if value is None:
            return []
        if not isinstance(value, list):
            raise InvalidArtifactInput(f"{field} must be a list")
        records: list[dict[str, Any]] = []
        for item in value:
            if not isinstance(item, dict):
                raise InvalidArtifactInput(f"{field} entries must be objects")
            records.append(item)
        return records

    @staticmethod
    def object_items(value: Any) -> list[dict[str, Any]]:
        """Keep only object entries from a display-only list, tolerating malformed input."""
        if not isinstance(value, list):
            return []
        return [item for item in value if isinstance(item, dict)]

    def _number(
        self,
        value: Any,
        field: str,
        *,
        minimum: float | None = None,
        maximum: float | None = None,
        whole: bool = False,
    ) -> float:
        if (
            isinstance(value, bool)
            or not isinstance(value, int | float)
            or not math.isfinite(value)
        ):
            raise InvalidArtifactInput(f"{field} must be a number")
        if whole and float(value) != int(value):
            raise InvalidArtifactInput(f"{field} must be an integer")
        if minimum is not None and value < minimum:
            raise InvalidArtifactInput(f"{field} must be >= {minimum}")
        if maximum is not None and value > maximum:
            raise InvalidArtifactInput(f"{field} must be <= {maximum}")
        return float(value)


class StorageUnavailable(ArtifactError):
    """Raised when the artifact object store cannot be reached or fails."""


@dataclass(frozen=True)
class Artifact:
    id: UUID
    tenant_id: UUID
    session_id: UUID
    artifact_type: str
    title: str
    summary: str
    payload: dict[str, Any]
    created_at: datetime
    object_key: str | None = None
    status: str = "pending_review"
    updated_at: datetime | None = None
    refs: list[str] | None = None
    revision: int = 1
    supersedes_artifact_id: UUID | None = None
    validation_state: str = "unverified"
    validation_report: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.artifact_type not in ARTIFACT_TYPES:
            raise InvalidArtifactInput(f"unknown artifact type: {self.artifact_type}")
        if self.status not in ARTIFACT_STATUSES:
            raise InvalidArtifactInput(f"unknown artifact status: {self.status}")
        if not self.title.strip():
            raise InvalidArtifactInput("artifact title is required")
        if self.validation_state not in {state.value for state in ArtifactValidationState}:
            raise InvalidArtifactInput("unknown artifact validation state")
        if self.validation_state == "verified":
            if self.validation_report is None:
                raise InvalidArtifactInput("verified artifact requires a validation report")
            report = ValidationReport.model_validate(self.validation_report)
            if not report.passed or report.artifact_id != str(self.id):
                raise InvalidArtifactInput("verified artifact report is not bound to this artifact")
        if self.revision < 1:
            raise InvalidArtifactInput("artifact revision must be positive")
        if self.supersedes_artifact_id == self.id:
            raise InvalidArtifactInput("an artifact cannot supersede itself")

    @classmethod
    def create(
        cls,
        *,
        tenant_id: UUID,
        session_id: UUID,
        artifact_type: str,
        title: str,
        summary: str,
        payload: dict[str, Any],
        artifact_id: UUID | None = None,
        object_key: str | None = None,
        refs: list[str] | None = None,
        revision: int = 1,
        supersedes_artifact_id: UUID | None = None,
        validation_state: str = "unverified",
        validation_report: dict[str, Any] | None = None,
        now: datetime,
    ) -> Artifact:
        if artifact_type not in ARTIFACT_TYPES:
            raise InvalidArtifactInput(f"unknown artifact type: {artifact_type}")
        if not isinstance(payload, dict):
            raise InvalidArtifactInput("artifact payload must be an object")
        return cls(
            id=artifact_id or Uuid7.new(),
            tenant_id=tenant_id,
            session_id=session_id,
            artifact_type=artifact_type,
            title=title.strip() or "未命名产物",
            summary=summary or "",
            payload=payload,
            object_key=object_key,
            status="pending_review",
            created_at=now,
            refs=refs or [],
            revision=revision,
            supersedes_artifact_id=supersedes_artifact_id,
            validation_state=validation_state,
            validation_report=validation_report,
        )

    def with_export(self, object_key: str, now: datetime) -> Artifact:
        if not object_key.strip():
            raise InvalidArtifactInput("object_key is required")
        return replace(self, object_key=object_key, updated_at=now)

    def decide(self, action: str, payload: dict[str, Any] | None, now: datetime) -> Artifact:
        if action not in ARTIFACT_ACTIONS:
            raise InvalidArtifactInput(f"unknown artifact action: {action}")
        rules = ArtifactPayloadRules()
        if action == "reject":
            return replace(self, status="rejected", updated_at=now)
        if action == "confirm":
            if self.validation_state in {"failed", "indeterminate"}:
                raise InvalidArtifactInput("失败或无法判定的探索记录不能确认为正式候选")
            rules.validate(self.artifact_type, self.payload)
            return replace(self, status="approved", updated_at=now)
        if not isinstance(payload, dict):
            raise InvalidArtifactInput("editing an artifact requires a payload object")
        rules.validate(self.artifact_type, payload)
        title, normalized = self._edited_title(payload)
        return replace(
            self,
            title=title,
            payload=normalized,
            id=Uuid7.new(),
            supersedes_artifact_id=self.id,
            revision=self.revision + 1,
            status="pending_review",
            updated_at=now,
        )

    def _edited_title(self, payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """Keep the artifact's authoritative title in sync with an edited plan title."""
        if self.artifact_type != "experiment_plan" or "title" not in payload:
            return self.title, payload
        raw_title = payload["title"]
        if not isinstance(raw_title, str):
            raise InvalidArtifactInput("artifact title must be a string")
        title = raw_title.strip()
        if not title:
            raise InvalidArtifactInput("artifact title is required")
        return title, {**payload, "title": title}
