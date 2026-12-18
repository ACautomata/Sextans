from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Protocol
from uuid import UUID

from sextans_contracts import (
    HandoffConfirmedEvent,
    HandoffDraft,
    HandoffDraftRequest,
    StageChain,
)

from application.artifact.model import Artifact, ArtifactNotFound
from application.artifact.repository import ArtifactRepository
from application.audit.model import AuditAction, AuditOutcome
from application.audit.repository import AuditSink
from application.handoff.model import (
    HandoffDocument,
    HandoffDraftUnavailable,
    HandoffInitializationNotRetryable,
    HandoffNotAllowed,
    HandoffNotFound,
    InvalidHandoffInput,
    OutboxEvent,
)
from application.handoff.repository import HandoffRepository, OutboxRepository
from application.identity.model import User
from application.session.model import (
    Session,
    SessionForbidden,
    SessionNotWritable,
)
from application.session.repository import SessionRepository
from application.session.use_case import GetSession


class HandoffRuntimeGateway(Protocol):
    def draft_handoff(self, request: HandoffDraftRequest) -> HandoffDraft: ...


class CreateHandoffDraft:
    """Generate a handoff document draft via the runtime and store it as draft."""

    def __init__(
        self,
        sessions: SessionRepository,
        handoffs: HandoffRepository,
        runtime: HandoffRuntimeGateway,
        audit: AuditSink | None = None,
    ) -> None:
        self._sessions = sessions
        self._handoffs = handoffs
        self._runtime = runtime
        self._audit = audit

    def execute(
        self, user: User, session_id: UUID, instruction: str, request_id: str
    ) -> HandoffDocument:
        session = GetSession(self._sessions, self._audit).execute(user, session_id)
        if not user.can_write_session(session.user_id, session.tenant_id):
            self._record_denied(user, session_id, "read_only_role")
            raise SessionForbidden(str(session_id))
        if session.status != "active":
            raise SessionNotWritable(f"session status is {session.status}")
        if not StageChain.can_handoff(session.stage, session.depth):
            raise HandoffNotAllowed("session cannot hand off at this stage or depth")
        request = HandoffDraftRequest(
            session_id=str(session.id),
            tenant_id=str(session.tenant_id),
            user_id=str(user.id),
            instruction=instruction or "",
            request_id=request_id,
        )
        draft = self._runtime.draft_handoff(request)
        if draft.from_stage != session.stage:
            raise HandoffDraftUnavailable("draft stage does not match session stage")
        document = HandoffDocument.create_draft(
            tenant_id=session.tenant_id,
            from_session_id=session.id,
            from_stage=session.stage,
            to_stage=draft.to_stage,
            depth=session.depth,
            instruction=instruction or "",
            prompt=draft.prompt,
            payload=draft.payload,
            artifact_refs=draft.artifact_refs,
            suggested_skills=draft.suggested_skills,
            redaction_notes=draft.redaction_notes,
            created_by=user.id,
            now=datetime.now(UTC),
        )
        stored = self._handoffs.add(document)
        if self._audit is not None:
            self._audit.record(
                tenant_id=user.tenant_id,
                actor_id=user.id,
                action=AuditAction.HANDOFF_DRAFT_CREATED,
                resource_type="handoff",
                resource_id=stored.id,
                detail={
                    "from_session_id": str(session.id),
                    "from_stage": stored.from_stage,
                    "to_stage": stored.to_stage,
                    "artifact_refs": len(stored.artifact_refs),
                    "suggested_skills": stored.suggested_skills,
                },
            )
        return stored

    def _record_denied(self, user: User, session_id: UUID, reason: str) -> None:
        if self._audit is None:
            return
        self._audit.record(
            tenant_id=user.tenant_id,
            actor_id=user.id,
            action=AuditAction.PERMISSION_DENIED,
            outcome=AuditOutcome.DENIED,
            resource_type="session",
            resource_id=session_id,
            detail={"reason": reason, "role": user.role},
        )


class ConfirmHandoff:
    """Confirm a draft in one transaction: handoff document + downstream session + outbox."""

    def __init__(
        self,
        sessions: SessionRepository,
        handoffs: HandoffRepository,
        outbox: OutboxRepository,
        audit: AuditSink | None = None,
    ) -> None:
        self._sessions = sessions
        self._handoffs = handoffs
        self._outbox = outbox
        self._audit = audit

    def execute(
        self,
        user: User,
        session_id: UUID,
        handoff_id: UUID,
        idempotency_key: str,
        edits: dict[str, Any],
        request_id: str,
    ) -> tuple[HandoffDocument, Session]:
        if not idempotency_key or not idempotency_key.strip():
            raise InvalidHandoffInput("Idempotency-Key is required")
        session = GetSession(self._sessions, self._audit).execute(user, session_id)
        if not user.can_write_session(session.user_id, session.tenant_id):
            if self._audit is not None:
                self._audit.record(
                    tenant_id=user.tenant_id,
                    actor_id=user.id,
                    action=AuditAction.PERMISSION_DENIED,
                    outcome=AuditOutcome.DENIED,
                    resource_type="session",
                    resource_id=session_id,
                    detail={"reason": "read_only_role", "role": user.role},
                )
            raise SessionForbidden(str(session_id))
        if session.status != "active":
            raise SessionNotWritable(f"session status is {session.status}")

        existing = self._handoffs.find_by_idempotency_key(session.tenant_id, idempotency_key)
        if existing is not None and existing.is_confirmed and existing.to_session_id is not None:
            downstream = self._sessions.get(session.tenant_id, existing.to_session_id)
            if downstream is not None:
                return existing, downstream

        document = self._handoffs.get_for_from_session(
            session.tenant_id, session.id, handoff_id
        )
        if document is None:
            raise HandoffNotFound(str(handoff_id))
        if document.is_confirmed and document.to_session_id is not None:
            downstream = self._sessions.get(session.tenant_id, document.to_session_id)
            if downstream is not None:
                return document, downstream
            raise HandoffNotFound(str(document.to_session_id))
        if not StageChain.can_handoff(session.stage, session.depth):
            raise HandoffNotAllowed("session cannot hand off at this stage or depth")
        try:
            StageChain.validate_transition(session.stage, document.to_stage, session.depth)
        except ValueError as exc:
            raise InvalidHandoffInput(str(exc)) from exc

        edited = document.apply_edits(
            prompt=edits.get("prompt"),
            payload=edits.get("payload"),
            artifact_refs=edits.get("artifact_refs"),
            suggested_skills=edits.get("suggested_skills"),
        )
        now = datetime.now(UTC)
        downstream = Session.create_downstream(
            parent=session,
            handoff_id=edited.id,
            stage=edited.to_stage,
            title=HandoffDocument.downstream_title(session.title, edited.to_stage),
            now=now,
        )
        confirmed = edited.confirm(
            to_session_id=downstream.id, idempotency_key=idempotency_key, now=now
        )
        event_payload = HandoffConfirmedEvent(
            handoff_id=str(confirmed.id),
            from_session_id=str(session.id),
            to_session_id=str(downstream.id),
            tenant_id=str(session.tenant_id),
            user_id=str(session.user_id),
            stage=confirmed.to_stage,
            instruction=confirmed.instruction,
            prompt=confirmed.prompt,
            payload=confirmed.payload,
            artifact_refs=confirmed.artifact_refs,
            suggested_skills=confirmed.suggested_skills,
            review_mode=downstream.review_mode,
            request_id=request_id,
        )
        outbox_event = OutboxEvent.create(
            tenant_id=session.tenant_id,
            aggregate_type="handoff",
            aggregate_id=confirmed.id,
            event_type="handoff.confirmed",
            payload=event_payload.model_dump(mode="json"),
            now=now,
        )
        stored, stored_session = self._handoffs.commit_confirmation(
            handoff=confirmed,
            from_session=session,
            downstream_session=downstream,
            outbox_event=outbox_event,
        )
        if self._audit is not None:
            self._audit.record(
                tenant_id=user.tenant_id,
                actor_id=user.id,
                action=AuditAction.HANDOFF_CONFIRMED,
                resource_type="handoff",
                resource_id=stored.id,
                detail={
                    "from_session_id": str(session.id),
                    "to_session_id": str(stored_session.id),
                    "to_stage": stored.to_stage,
                    "artifact_refs": len(stored.artifact_refs),
                },
            )
        return stored, stored_session


class RetryHandoffInitialization:
    """Re-enqueue initialization of a downstream session without losing its handoff document."""

    def __init__(
        self,
        sessions: SessionRepository,
        handoffs: HandoffRepository,
        outbox: OutboxRepository,
        audit: AuditSink | None = None,
    ) -> None:
        self._sessions = sessions
        self._handoffs = handoffs
        self._outbox = outbox
        self._audit = audit

    def execute(self, user: User, session_id: UUID, request_id: str) -> Session:
        session = GetSession(self._sessions, self._audit).execute(user, session_id)
        if not user.can_write_session(session.user_id, session.tenant_id):
            raise SessionForbidden(str(session_id))
        if session.status == "active":
            return session
        if session.status not in ("initializing_failed", "initializing"):
            raise HandoffInitializationNotRetryable(
                f"session status is {session.status}"
            )
        handoff = self._handoffs.get_incoming(session.tenant_id, session.id)
        if handoff is None or not handoff.is_confirmed:
            raise HandoffNotFound(str(session_id))
        now = datetime.now(UTC)
        updated = self._sessions.set_status(
            session.tenant_id, session.id, "initializing", now
        )
        event_payload = HandoffConfirmedEvent(
            handoff_id=str(handoff.id),
            from_session_id=str(handoff.from_session_id),
            to_session_id=str(session.id),
            tenant_id=str(session.tenant_id),
            user_id=str(session.user_id),
            stage=handoff.to_stage,
            instruction=handoff.instruction,
            prompt=handoff.prompt,
            payload=handoff.payload,
            artifact_refs=handoff.artifact_refs,
            suggested_skills=handoff.suggested_skills,
            review_mode=session.review_mode,
            request_id=request_id,
        )
        self._outbox.add(
            OutboxEvent.create(
                tenant_id=session.tenant_id,
                aggregate_type="handoff",
                aggregate_id=handoff.id,
                event_type="handoff.confirmed",
                payload=event_payload.model_dump(mode="json"),
                now=now,
            )
        )
        if self._audit is not None:
            self._audit.record(
                tenant_id=user.tenant_id,
                actor_id=user.id,
                action=AuditAction.HANDOFF_RETRY_INITIALIZED,
                resource_type="session",
                resource_id=session.id,
                detail={"handoff_id": str(handoff.id)},
            )
        return updated or session


class ListHandoffs:
    def __init__(
        self,
        sessions: SessionRepository,
        handoffs: HandoffRepository,
        audit: AuditSink | None = None,
    ) -> None:
        self._sessions = sessions
        self._handoffs = handoffs
        self._audit = audit

    def execute(
        self, user: User, session_id: UUID
    ) -> tuple[list[HandoffDocument], HandoffDocument | None]:
        session = GetSession(self._sessions, self._audit).execute(user, session_id)
        outgoing = self._handoffs.list_outgoing(session.tenant_id, session.id)
        incoming = self._handoffs.get_incoming(session.tenant_id, session.id)
        return outgoing, incoming


class GetHandoffContext:
    """Downstream context boundary: only the handoff document and its referenced artifacts."""

    def __init__(
        self,
        sessions: SessionRepository,
        handoffs: HandoffRepository,
        artifacts: ArtifactRepository,
        audit: AuditSink | None = None,
    ) -> None:
        self._sessions = sessions
        self._handoffs = handoffs
        self._artifacts = artifacts
        self._audit = audit

    def execute(
        self, user: User, session_id: UUID
    ) -> tuple[HandoffDocument | None, list[Artifact]]:
        session = GetSession(self._sessions, self._audit).execute(user, session_id)
        handoff = self._handoffs.get_incoming(session.tenant_id, session.id)
        if handoff is None or not handoff.is_confirmed:
            return None, []
        referenced: list[Artifact] = []
        for raw_ref in handoff.artifact_refs:
            try:
                artifact_id = UUID(str(raw_ref))
            except ValueError:
                continue
            artifact = self._artifacts.get(
                handoff.tenant_id, handoff.from_session_id, artifact_id
            )
            if artifact is not None:
                referenced.append(artifact)
        return handoff, referenced

    def referenced_artifact(
        self, user: User, session_id: UUID, artifact_id: UUID
    ) -> Artifact:
        session = GetSession(self._sessions, self._audit).execute(user, session_id)
        handoff = self._handoffs.get_incoming(session.tenant_id, session.id)
        if handoff is None or not handoff.is_confirmed:
            raise ArtifactNotFound(str(artifact_id))
        if str(artifact_id) not in handoff.artifact_refs:
            raise ArtifactNotFound(str(artifact_id))
        artifact = self._artifacts.get(
            handoff.tenant_id, handoff.from_session_id, artifact_id
        )
        if artifact is None:
            raise ArtifactNotFound(str(artifact_id))
        return artifact
