from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from uuid import UUID

from sextans_contracts import (
    InterruptAction,
    InterruptResponse,
    ReviewMode,
    RuntimeCancelRequest,
    RuntimeMessage,
    RuntimeResumeRequest,
    RuntimeRunRequest,
    SSEEvent,
)

from application.audit.model import AuditAction, AuditOutcome
from application.audit.repository import AuditSink
from application.identity.model import User
from application.session.model import (
    REVIEW_MODES,
    RUN_STATES,
    InvalidSessionInput,
    Message,
    Session,
    SessionForbidden,
    SessionNotFound,
    SessionNotWritable,
    ToolCall,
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


class GetLineage:
    """Return the user's session lineage tree ordered parents-first (recursive CTE)."""

    def __init__(self, sessions: SessionRepository) -> None:
        self._sessions = sessions

    def execute(self, user: User) -> list[Session]:
        return self._sessions.lineage_for_user(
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
        now = datetime.now(UTC)
        self._sessions.claim_run(session.tenant_id, session.id, now)
        message = self._sessions.append_message(
            tenant_id=session.tenant_id,
            session_id=session.id,
            role="user",
            content=blocks,
            now=now,
        )
        run_request = RuntimeRunRequest(
            session_id=session.id,
            tenant_id=session.tenant_id,
            user_id=user.id,
            stage=session.stage,
            message=RuntimeMessage(id=message.id, seq=message.seq, content=blocks),
            request_id=request_id,
            review_mode=ReviewMode(session.review_mode),
            role=user.role,
        )
        try:
            run_id = self._runtime.start_run(run_request)
        except Exception:
            self._sessions.release_run(session.tenant_id, session.id, datetime.now(UTC))
            raise
        self._sessions.set_active_run(session.tenant_id, session.id, run_id, datetime.now(UTC))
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
        self,
        tenant_id: UUID,
        session_id: UUID,
        content: list[dict],
        event_id: str,
        status: str = "completed",
        stream_id: str | None = None,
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
            status=status,
            stream_id=stream_id,
        )


class RecordSessionStatus:
    """Consumer-side use case: apply a runtime session.status event to the session row."""

    def __init__(self, sessions: SessionRepository) -> None:
        self._sessions = sessions

    def execute(self, tenant_id: UUID, session_id: UUID, run_state: str) -> Session | None:
        now = datetime.now(UTC)
        if run_state == "initializing_failed":
            return self._sessions.set_status(
                tenant_id, session_id, "initializing_failed", now
            )
        if run_state not in RUN_STATES:
            raise InvalidSessionInput(f"unknown run state: {run_state}")
        session = self._sessions.get(tenant_id, session_id)
        if session is not None and session.status == "initializing":
            self._sessions.set_status(tenant_id, session_id, "active", now)
        return self._sessions.set_run_state(tenant_id, session_id, run_state, now)


class RecordSkillActivation:
    """Consumer-side use case: persist skill.activated / skill.deactivated as a system message."""

    SKILL_ACTIONS = ("activated", "deactivated")

    def __init__(self, sessions: SessionRepository) -> None:
        self._sessions = sessions

    def execute(
        self,
        tenant_id: UUID,
        session_id: UUID,
        event_id: str,
        skill_id: str,
        name: str,
        action: str,
    ) -> Message:
        if action not in self.SKILL_ACTIONS:
            raise InvalidSessionInput(f"unknown skill action: {action}")
        session = self._sessions.get(tenant_id, session_id)
        if session is None:
            raise SessionNotFound(str(session_id))
        if not session.accepts_messages:
            raise SessionNotWritable(f"session status is {session.status}")
        verb = "已启用能力" if action == "activated" else "已停用能力"
        return self._sessions.append_message(
            tenant_id=tenant_id,
            session_id=session_id,
            role="system",
            content=[{"type": "text", "text": f"{verb}：{name}"}],
            now=datetime.now(UTC),
            event_id=event_id,
            skill_activations=[{"skill_id": skill_id, "name": name, "action": action}],
        )


class SetReviewMode:
    def __init__(self, sessions: SessionRepository) -> None:
        self._sessions = sessions

    def execute(self, user: User, session_id: UUID, mode: str) -> Session:
        if mode not in REVIEW_MODES:
            raise InvalidSessionInput(f"unknown review mode: {mode}")
        session = GetSession(self._sessions).execute(user, session_id)
        if not user.can_write_session(session.user_id, session.tenant_id):
            raise SessionForbidden(str(session_id))
        if not session.accepts_messages:
            raise SessionNotWritable(f"session status is {session.status}")
        return self._sessions.set_review_mode(
            session.tenant_id, session.id, mode, datetime.now(UTC)
        )


class ResumeInterrupt:
    """Forward a human gate decision to the agent runtime with an idempotency key."""

    def __init__(self, sessions: SessionRepository, runtime: AgentRuntimeGateway) -> None:
        self._sessions = sessions
        self._runtime = runtime

    def execute(
        self,
        user: User,
        session_id: UUID,
        interrupt_id: str,
        action: str,
        args: dict | None,
        idempotency_key: str,
        request_id: str,
    ) -> str:
        session = GetSession(self._sessions).execute(user, session_id)
        if not user.can_write_session(session.user_id, session.tenant_id):
            raise SessionForbidden(str(session_id))
        if not session.accepts_messages:
            raise SessionNotWritable(f"session status is {session.status}")
        if not idempotency_key or not idempotency_key.strip():
            raise InvalidSessionInput("Idempotency-Key is required")
        try:
            interrupt_action = InterruptAction(action)
        except ValueError as exc:
            raise InvalidSessionInput(f"unknown interrupt action: {action}") from exc
        if interrupt_action == InterruptAction.EDIT and not isinstance(args, dict):
            raise InvalidSessionInput("edit requires args")
        if args is not None and not isinstance(args, dict):
            raise InvalidSessionInput("args must be an object")
        request = RuntimeResumeRequest(
            session_id=session.id,
            tenant_id=session.tenant_id,
            user_id=user.id,
            interrupt_id=interrupt_id,
            idempotency_key=idempotency_key,
            response=InterruptResponse(action=interrupt_action, args=args),
            request_id=request_id,
        )
        run_id = self._runtime.resume(request, idempotency_key)
        if session.run_state != "idle":
            now = datetime.now(UTC)
            self._sessions.set_run_state(session.tenant_id, session.id, "running", now)
            self._sessions.set_active_run(session.tenant_id, session.id, run_id, now)
        return run_id


class StopRun:
    """Cancel the session's active run; streamed partial output is persisted by the consumer."""

    def __init__(
        self,
        sessions: SessionRepository,
        runtime: AgentRuntimeGateway,
        audit: AuditSink | None = None,
    ) -> None:
        self._sessions = sessions
        self._runtime = runtime
        self._audit = audit

    def execute(self, user: User, session_id: UUID, request_id: str) -> tuple[Session, bool]:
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
        if session.run_state != "running":
            return session, False
        request = RuntimeCancelRequest(
            session_id=session.id,
            tenant_id=session.tenant_id,
            user_id=user.id,
            run_id=session.active_run_id,
            request_id=request_id,
        )
        cancelled = self._runtime.cancel(request)
        if cancelled and self._audit is not None:
            self._audit.record(
                tenant_id=user.tenant_id,
                actor_id=user.id,
                action=AuditAction.RUN_STOPPED,
                resource_type="session",
                resource_id=session.id,
                detail={"run_id": session.active_run_id},
            )
        return session, cancelled


class RecordToolCall:
    """Consumer-side use case: persist review and execution events as ToolCall rows."""

    def __init__(self, sessions: SessionRepository) -> None:
        self._sessions = sessions

    def review_decided(
        self,
        *,
        tenant_id: UUID,
        session_id: UUID,
        tool_call_id: str,
        tool_name: str,
        mcp_server: str,
        input: dict,
        decision: str,
        reason: str,
        now: datetime,
    ) -> ToolCall:
        return self._sessions.record_tool_call_review(
            tenant_id=tenant_id,
            session_id=session_id,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            mcp_server=mcp_server,
            input=input,
            decision=decision,
            reason=reason,
            now=now,
        )

    def started(
        self,
        *,
        tenant_id: UUID,
        session_id: UUID,
        tool_call_id: str,
        tool_name: str,
        mcp_server: str,
        input: dict,
        review_result: str,
        now: datetime,
    ) -> ToolCall:
        return self._sessions.record_tool_call_started(
            tenant_id=tenant_id,
            session_id=session_id,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            mcp_server=mcp_server,
            input=input,
            review_result=review_result,
            now=now,
        )

    def completed(
        self,
        *,
        tenant_id: UUID,
        session_id: UUID,
        tool_call_id: str,
        tool_name: str,
        status: str,
        output: object,
        error: dict | None,
        duration_ms: int,
        review_result: str,
        now: datetime,
    ) -> ToolCall:
        return self._sessions.record_tool_call_completed(
            tenant_id=tenant_id,
            session_id=session_id,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            status=status,
            output=output,
            error=error,
            duration_ms=duration_ms,
            review_result=review_result,
            now=now,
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
    "GetLineage",
    "GetSession",
    "InvalidSessionInput",
    "ListMessages",
    "ListSessions",
    "RecordAssistantMessage",
    "RecordSessionStatus",
    "RecordSkillActivation",
    "RecordToolCall",
    "ResumeInterrupt",
    "SendMessage",
    "SetReviewMode",
    "StopRun",
    "StreamSessionEvents",
]
