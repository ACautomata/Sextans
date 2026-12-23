from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from application.artifact.model import (
    ARTIFACT_ACTIONS,
    Artifact,
    ArtifactNotFound,
    InvalidArtifactInput,
)
from application.artifact.repository import ArtifactRepository
from application.audit.model import AuditAction
from application.audit.repository import AuditSink
from application.identity.model import User
from application.session.access import SessionAccessGuard
from application.session.repository import SessionRepository


class RecordArtifact:
    """Consumer-side use case: persist an artifact.created event as an Artifact row."""

    def __init__(
        self, artifacts: ArtifactRepository, sessions: SessionRepository | None = None
    ) -> None:
        self._artifacts = artifacts
        self._sessions = sessions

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
    ) -> Artifact:
        if self._sessions is not None:
            session = self._sessions.get(tenant_id, session_id)
            if session is not None:
                session.require_writable()
        existing = self._artifacts.get(tenant_id, session_id, artifact_id)
        if existing is not None:
            return existing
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
        self._access.require_write(
            user, session, resource_type="artifact", resource_id=artifact_id
        )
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
