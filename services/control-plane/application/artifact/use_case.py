from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sextans.contracts import ArtifactCard, ArtifactType

from application.artifact.model import (
    ARTIFACT_ACTIONS,
    Artifact,
    ArtifactNotFound,
    InvalidArtifactInput,
)
from application.artifact.repository import ArtifactRepository
from application.artifact.validation import AuthoritativeArtifactValidation
from application.audit.model import AuditAction
from application.audit.repository import AuditSink
from application.identity.model import User
from application.session.access import SessionAccessGuard
from application.session.repository import SessionRepository


class RecordArtifact:
    """Consumer-side use case: persist an artifact.created event as an Artifact row."""

    def __init__(
        self,
        artifacts: ArtifactRepository,
        sessions: SessionRepository | None = None,
        validation: AuthoritativeArtifactValidation | None = None,
    ) -> None:
        self._artifacts = artifacts
        self._sessions = sessions
        self._validation = validation

    def execute(
        self,
        *,
        tenant_id: UUID,
        session_id: UUID,
        artifact_id: UUID,
        artifact_type: str,
        title: str,
        summary: str,
        payload: dict[str, Any],
        object_key: str | None = None,
        refs: list[str] | None = None,
        supersedes_artifact_id: UUID | None = None,
        revision: int = 1,
        card: dict[str, Any] | None = None,
        validation_state: str = "unverified",
        validation_report: dict[str, Any] | None = None,
    ) -> Artifact:
        if self._sessions is not None:
            session = self._sessions.get(tenant_id, session_id)
            if session is not None:
                session.require_writable()
        existing = self._artifacts.get(tenant_id, session_id, artifact_id)
        if existing is not None:
            if card is not None and existing.validation_report != card.get("validation"):
                raise InvalidArtifactInput("重复产物身份不能绑定另一份核验报告")
            return existing
        if (
            artifact_type == ArtifactType.EXPERIMENT_PLANNING_REPORT
            and card is None
        ):
            raise InvalidArtifactInput("实验规划报告缺少权威核验卡片，不能发布")
        if card is not None:
            parsed = ArtifactCard.model_validate(card)
            if (
                parsed.artifact_type
                in {
                    ArtifactType.FORMULATION_CANDIDATES,
                    ArtifactType.MOLECULE_CANDIDATES,
                    ArtifactType.EXPERIMENT_PLANNING_REPORT,
                }
                and parsed.validation is None
            ):
                raise InvalidArtifactInput("候选产物缺少权威核验报告，不能发布")
            if str(parsed.artifact_id) != str(artifact_id):
                raise InvalidArtifactInput("产物卡片身份与事件不一致")
            if self._validation is None:
                raise InvalidArtifactInput("领域产物尚未接入权威核验服务")
            verified = self._validation.verify(tenant_id, artifact_type, parsed)
            payload = verified.payload
            validation_state = verified.report.artifact_state.value
            validation_report = verified.report.model_dump(mode="json")
        previous = None
        if supersedes_artifact_id is not None:
            previous = self._artifacts.get(tenant_id, session_id, supersedes_artifact_id)
            if previous is None:
                raise InvalidArtifactInput("superseded artifact does not exist in this session")
            if previous.artifact_type != artifact_type:
                raise InvalidArtifactInput("a revision must preserve its artifact type")
        artifact = Artifact.create(
            tenant_id=tenant_id,
            session_id=session_id,
            artifact_type=artifact_type,
            title=title,
            summary=summary,
            payload=payload,
            artifact_id=artifact_id,
            object_key=object_key,
            refs=refs,
            revision=(previous.revision + 1) if previous is not None else revision,
            supersedes_artifact_id=supersedes_artifact_id,
            validation_state=validation_state,
            validation_report=validation_report,
            now=datetime.now(UTC),
        )
        return self._artifacts.add(artifact)


class ListArtifacts:
    def __init__(
        self,
        sessions: SessionRepository,
        artifacts: ArtifactRepository,
        audit: AuditSink | None = None,
    ) -> None:
        self._sessions = sessions
        self._artifacts = artifacts
        self._audit = audit
        self._access = SessionAccessGuard(sessions, audit)

    def execute(self, user: User, session_id: UUID) -> list[Artifact]:
        session = self._access.load(user, session_id)
        return self._artifacts.list_for_session(session.tenant_id, session.id)


class DecideArtifact:
    """Apply a user's confirm / edit / reject decision to an artifact."""

    ACTION_AUDIT = {
        "confirm": AuditAction.ARTIFACT_CONFIRMED,
        "edit": AuditAction.ARTIFACT_EDITED,
        "reject": AuditAction.ARTIFACT_REJECTED,
    }

    def __init__(
        self,
        sessions: SessionRepository,
        artifacts: ArtifactRepository,
        audit: AuditSink | None = None,
    ) -> None:
        self._sessions = sessions
        self._artifacts = artifacts
        self._audit = audit
        self._access = SessionAccessGuard(sessions, audit)

    def execute(
        self,
        user: User,
        session_id: UUID,
        artifact_id: UUID,
        action: str,
        payload: dict[str, Any] | None,
    ) -> Artifact:
        if action not in ARTIFACT_ACTIONS:
            raise InvalidArtifactInput(f"unknown artifact action: {action}")
        session = self._access.load(user, session_id)
        self._access.require_write(user, session, resource_type="artifact", resource_id=artifact_id)
        session.require_writable()
        artifact = self._artifacts.get(session.tenant_id, session.id, artifact_id)
        if artifact is None:
            raise ArtifactNotFound(str(artifact_id))
        decision = artifact.decide(action, payload, datetime.now(UTC))
        if action == "edit":
            decision = self._artifacts.add_revision(decision)
        else:
            decision = self._artifacts.update(decision)
        updated = decision
        if self._audit is not None:
            self._audit.record(
                tenant_id=user.tenant_id,
                actor_id=user.id,
                action=self.ACTION_AUDIT[action],
                resource_type="artifact",
                resource_id=artifact.id if action == "edit" else updated.id,
                detail={
                    "session_id": str(session.id),
                    "revision_id": str(updated.id),
                    "artifact_type": updated.artifact_type,
                    "action": action,
                },
            )
        return updated
