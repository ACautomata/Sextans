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
from application.session.model import SessionNotWritable
from application.session.repository import SessionRepository


class RecordArtifact:
    """Consumer-side use case: persist an artifact.created event as an Artifact row."""

    def __init__(self, artifacts: ArtifactRepository) -> None:
        self._artifacts = artifacts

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
    ) -> Artifact:
        existing = self._artifacts.get(tenant_id, session_id, artifact_id)
        if existing is not None:
            return existing
        artifact = Artifact.create(
            tenant_id=tenant_id,
            session_id=session_id,
            artifact_type=artifact_type,
            title=title,
            summary=summary,
            payload=payload,
            artifact_id=artifact_id,
            object_key=object_key,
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
        if not session.accepts_messages:
            raise SessionNotWritable(f"session status is {session.status}")
        artifact = self._artifacts.get(session.tenant_id, session.id, artifact_id)
        if artifact is None:
            raise ArtifactNotFound(str(artifact_id))
        updated = self._artifacts.update(artifact.decide(action, payload, datetime.now(UTC)))
        if self._audit is not None:
            self._audit.record(
                tenant_id=user.tenant_id,
                actor_id=user.id,
                action=self.ACTION_AUDIT[action],
                resource_type="artifact",
                resource_id=updated.id,
                detail={
                    "session_id": str(session.id),
                    "artifact_type": updated.artifact_type,
                    "action": action,
                },
            )
        return updated
