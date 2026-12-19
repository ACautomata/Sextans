from __future__ import annotations

from uuid import UUID

from application.audit.model import AuditAction, AuditOutcome
from application.audit.repository import AuditSink
from application.identity.model import User
from application.session.model import Session, SessionForbidden, SessionNotFound
from application.session.repository import SessionRepository


class SessionAccessGuard:
    """Loads sessions for a user and enforces ownership, write roles and denial auditing."""

    def __init__(self, sessions: SessionRepository, audit: AuditSink | None = None) -> None:
        self._sessions = sessions
        self._audit = audit

    def load(self, user: User, session_id: UUID) -> Session:
        session = self._sessions.get(user.tenant_id, session_id)
        if session is None:
            raise SessionNotFound(str(session_id))
        if not user.can_access_session(session.user_id, session.tenant_id):
            self.record_denied(
                user,
                resource_type="session",
                resource_id=session_id,
                reason="not_session_owner",
            )
            raise SessionForbidden(str(session_id))
        return session

    def require_write(
        self,
        user: User,
        session: Session,
        *,
        resource_type: str = "session",
        resource_id: UUID | None = None,
    ) -> None:
        if user.can_write_session(session.user_id, session.tenant_id):
            return
        reason = (
            "read_only_role" if not user.can_create_session() else "not_session_owner"
        )
        self.record_denied(
            user,
            resource_type=resource_type,
            resource_id=resource_id if resource_id is not None else session.id,
            reason=reason,
        )
        raise SessionForbidden(str(session.id))

    def record_denied(
        self,
        user: User,
        *,
        resource_type: str,
        resource_id: UUID | None,
        reason: str,
    ) -> None:
        if self._audit is None:
            return
        self._audit.record(
            tenant_id=user.tenant_id,
            actor_id=user.id,
            action=AuditAction.PERMISSION_DENIED,
            outcome=AuditOutcome.DENIED,
            resource_type=resource_type,
            resource_id=resource_id,
            detail={"reason": reason, "role": user.role},
        )
