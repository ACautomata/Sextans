from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from uuid import UUID

from sextans_contracts import RuntimeMessage, RuntimeRunRequest, SSEEvent

from application.audit.model import AuditAction, AuditOutcome
from application.audit.repository import AuditSink
from application.identity.model import User
from application.session.model import (
    InvalidSessionInput,
    Message,
    Session,
    SessionForbidden,
    SessionNotFound,
    SessionNotWritable,
)
from application.session.repository import (
    AgentRuntimeGateway,
    EventStreamReader,
    SessionRepository,
)


class CreateSession:
    def __init__(self, sessions: SessionRepository, audit: AuditSink | None = None) -> None:
        self._sessions = sessions
        self._audit = audit

    def execute(self, user: User, *, stage: str = "molecule", title: str | None = None) -> Session:
        if not user.can_create_session():
            self._record_denied(user, None, "role_cannot_create_sessions")
            raise SessionForbidden("role cannot create sessions")
        session = Session.create(
            tenant_id=user.tenant_id,
            user_id=user.id,
            stage=stage,
            title=title,
            now=datetime.now(UTC),
        )
        self._sessions.add(session)
        if self._audit is not None:
            self._audit.record(
                tenant_id=user.tenant_id,
                actor_id=user.id,
                action=AuditAction.SESSION_CREATED,
                resource_type="session",
                resource_id=session.id,
                detail={"stage": session.stage, "depth": session.depth},
            )
        return session

    def _record_denied(self, user: User, session_id: UUID | None, reason: str) -> None:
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


class ListSessions:
    def __init__(self, sessions: SessionRepository) -> None:
        self._sessions = sessions

    def execute(self, user: User) -> list[Session]:
        return self._sessions.list_for_user(
            user.tenant_id, user.id, include_all=user.role == "admin"
        )


class GetSession:
    def __init__(self, sessions: SessionRepository, audit: AuditSink | None = None) -> None:
        self._sessions = sessions
        self._audit = audit

    def execute(self, user: User, session_id: UUID) -> Session:
        session = self._sessions.get(user.tenant_id, session_id)
        if session is None:
            raise SessionNotFound(str(session_id))
        if not user.can_access_session(session.user_id, session.tenant_id):
            if self._audit is not None:
                self._audit.record(
                    tenant_id=user.tenant_id,
                    actor_id=user.id,
                    action=AuditAction.PERMISSION_DENIED,
                    outcome=AuditOutcome.DENIED,
                    resource_type="session",
                    resource_id=session_id,
                    detail={"reason": "not_session_owner", "role": user.role},
                )
            raise SessionForbidden(str(session_id))
        return session


class ListMessages:
    def __init__(self, sessions: SessionRepository, audit: AuditSink | None = None) -> None:
        self._sessions = sessions
        self._audit = audit

    def execute(self, user: User, session_id: UUID) -> list[Message]:
        session = GetSession(self._sessions, self._audit).execute(user, session_id)
        return self._sessions.list_messages(session.tenant_id, session.id)


class SendMessage:
    """Persist the user message, then hand the run to the agent runtime."""

    def __init__(
        self,
        sessions: SessionRepository,
        runtime: AgentRuntimeGateway,
        audit: AuditSink | None = None,
    ) -> None:
        self._sessions = sessions
        self._runtime = runtime
        self._audit = audit

    def execute(
        self,
        user: User,
        session_id: UUID,
        content: str | list[dict],
        request_id: str,
    ) -> tuple[Message, str]:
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
        if not session.accepts_messages:
            raise SessionNotWritable(f"session status is {session.status}")
        blocks = Message.normalize_content(content)
        message = self._sessions.append_message(
            tenant_id=session.tenant_id,
            session_id=session.id,
            role="user",
            content=blocks,
            now=datetime.now(UTC),
        )
        run_request = RuntimeRunRequest(
            session_id=session.id,
            tenant_id=session.tenant_id,
            user_id=user.id,
            stage=session.stage,
            message=RuntimeMessage(id=message.id, seq=message.seq, content=blocks),
            request_id=request_id,
        )
        run_id = self._runtime.start_run(run_request)
        if self._audit is not None:
            self._audit.record(
                tenant_id=user.tenant_id,
                actor_id=user.id,
                action=AuditAction.MESSAGE_SENT,
                resource_type="session",
                resource_id=session.id,
                detail={"message_id": str(message.id), "seq": message.seq},
            )
        return message, run_id


class ArchiveSession:
    """Archive a session so it becomes read-only."""

    def __init__(self, sessions: SessionRepository, audit: AuditSink | None = None) -> None:
        self._sessions = sessions
        self._audit = audit

    def execute(self, user: User, session_id: UUID) -> Session:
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
        if session.status == "archived":
            return session
        archived = self._sessions.archive(session.tenant_id, session.id, datetime.now(UTC))
        if self._audit is not None:
            self._audit.record(
                tenant_id=user.tenant_id,
                actor_id=user.id,
                action=AuditAction.SESSION_ARCHIVED,
                resource_type="session",
                resource_id=archived.id,
                detail={"stage": archived.stage},
            )
        return archived


class RecordAssistantMessage:
    """Consumer-side use case: turn a runtime message.completed event into a Message row."""

    def __init__(self, sessions: SessionRepository) -> None:
        self._sessions = sessions

    def execute(
        self, tenant_id: UUID, session_id: UUID, content: list[dict], event_id: str
    ) -> Message:
        session = self._sessions.get(tenant_id, session_id)
        if session is None:
            raise SessionNotFound(str(session_id))
        if not session.accepts_messages:
            raise SessionNotWritable(f"session status is {session.status}")
        blocks = Message.normalize_content(content)
        return self._sessions.append_message(
            tenant_id=tenant_id,
            session_id=session_id,
            role="assistant",
            content=blocks,
            now=datetime.now(UTC),
            event_id=event_id,
        )


class StreamSessionEvents:
    """SSE gateway use case: authorize, then relay the session's Redis event stream."""

    def __init__(
        self,
        sessions: SessionRepository,
        events: EventStreamReader,
        audit: AuditSink | None = None,
    ) -> None:
        self._sessions = sessions
        self._events = events
        self._audit = audit

    def execute(
        self, user: User, session_id: UUID, after_id: str, block_ms: int = 15000
    ) -> AsyncIterator[tuple[str, SSEEvent] | None]:
        session = GetSession(self._sessions, self._audit).execute(user, session_id)
        return self._events.read_after(session.id, after_id, block_ms)


__all__ = [
    "ArchiveSession",
    "CreateSession",
    "GetSession",
    "InvalidSessionInput",
    "ListMessages",
    "ListSessions",
    "RecordAssistantMessage",
    "SendMessage",
    "StreamSessionEvents",
]
