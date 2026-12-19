from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any
from uuid import UUID

from sextans_common import Uuid7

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

    def __post_init__(self) -> None:
        if self.artifact_type not in ARTIFACT_TYPES:
            raise InvalidArtifactInput(f"unknown artifact type: {self.artifact_type}")
        if self.status not in ARTIFACT_STATUSES:
            raise InvalidArtifactInput(f"unknown artifact status: {self.status}")
        if not self.title.strip():
            raise InvalidArtifactInput("artifact title is required")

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
        )

    def with_export(self, object_key: str, now: datetime) -> Artifact:
        if not object_key.strip():
            raise InvalidArtifactInput("object_key is required")
        return replace(self, object_key=object_key, updated_at=now)

    def decide(
        self, action: str, payload: dict[str, Any] | None, now: datetime
    ) -> Artifact:
        if action not in ARTIFACT_ACTIONS:
            raise InvalidArtifactInput(f"unknown artifact action: {action}")
        if action == "confirm":
            return replace(self, status="approved", updated_at=now)
        if action == "reject":
            return replace(self, status="rejected", updated_at=now)
        if not isinstance(payload, dict):
            raise InvalidArtifactInput("editing an artifact requires a payload object")
        return replace(self, status="approved", payload=payload, updated_at=now)
