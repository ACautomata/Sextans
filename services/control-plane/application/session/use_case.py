from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sextans.common import Uuid7
from sextans.contracts import (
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
from application.events.model import EventInput, MainRunPolicy
from application.events.repository import StopEventRepository
from application.events.use_case import DispatchTaskEvents, ReceiveEvent
from application.identity.model import User
from application.session.access import SessionAccessGuard
from application.session.confirmation import (
    ConfirmationDecision,
    ConfirmationNotFound,
    ConfirmationRequest,
)
from application.session.model import (
    DEFAULT_MAX_MESSAGE_CONTENT_LENGTH,
    DEFAULT_MAX_SESSION_TITLE_LENGTH,
    DEFAULT_RUN_LEASE_SECONDS,
    REVIEW_MODES,
    RUN_STATES,
    EventCursor,
    InterruptNotPending,
    InvalidSessionInput,
    Message,
    Session,
    SessionBusy,
    SessionForbidden,
    SessionNotFound,
    ToolCall,
)
from application.session.repository import AgentRuntimeGateway, EventStreamReader, SessionRepository


class CreateSession:
    def __init__(
        self,
        sessions: SessionRepository,
        audit: AuditSink | None = None,
        *,
        max_title_length: int = DEFAULT_MAX_SESSION_TITLE_LENGTH,
    ) -> None:
        self._sessions = sessions
        self._audit = audit
        self._access = SessionAccessGuard(sessions, audit)
        self._max_title_length = max_title_length

    def execute(self, user: User, *, stage: str | None = None, title: str | None = None) -> Session:
        if not user.can_create_session():
            self._access.record_denied(
                user,
                resource_type="session",
                resource_id=None,
                reason="role_cannot_create_sessions",
            )
            raise SessionForbidden("role cannot create sessions")
        session = Session.create(
            tenant_id=user.tenant_id,
            user_id=user.id,
            stage=stage,
            title=title,
            now=datetime.now(UTC),
            max_title_length=self._max_title_length,
        )
        self._sessions.add(session)
        if self._audit is not None:
            self._audit.record(
                tenant_id=user.tenant_id,
                actor_id=user.id,
                action=AuditAction.SESSION_CREATED,
                resource_type="session",
                resource_id=session.id,
                detail={"kind": session.kind, "stage": session.stage, "depth": session.depth},
            )
        return session


class ListSessions:
    def __init__(self, sessions: SessionRepository) -> None:
        self._sessions = sessions

    def execute(self, user: User) -> list[Session]:
        return self._sessions.list_for_user(
            user.tenant_id, user.id, include_all=user.can_view_all_sessions()
        )


class GetLineage:
    """Return the user's session lineage tree ordered parents-first (recursive CTE)."""

    def __init__(self, sessions: SessionRepository) -> None:
        self._sessions = sessions

    def execute(self, user: User) -> list[Session]:
        return self._sessions.lineage_for_user(
            user.tenant_id, user.id, include_all=user.can_view_all_sessions()
        )


class GetSession:
    def __init__(self, sessions: SessionRepository, audit: AuditSink | None = None) -> None:
        self._access = SessionAccessGuard(sessions, audit)

    def execute(self, user: User, session_id: UUID) -> Session:
        return self._access.load(user, session_id)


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
        *,
        max_message_length: int = DEFAULT_MAX_MESSAGE_CONTENT_LENGTH,
        run_lease_seconds: int = DEFAULT_RUN_LEASE_SECONDS,
        events: Any | None = None,
    ) -> None:
        self._sessions = sessions
        self._runtime = runtime
        self._audit = audit
        self._events = events
        self._access = SessionAccessGuard(sessions, audit)
        self._max_message_length = max_message_length
        self._run_lease_seconds = run_lease_seconds

    def execute(
        self,
        user: User,
        session_id: UUID,
        content: str | list[dict],
        request_id: str,
    ) -> tuple[Message, str]:
        session = self._access.load(user, session_id)
        self._access.require_write(user, session)
        session.require_writable()
        blocks = Message.normalize_content(content, max_text_length=self._max_message_length)
        now = datetime.now(UTC)
        if session.kind == "research_task" and self._events is not None:
            event_id = f"user:{session.id}:{request_id}"
            message = self._sessions.append_message(
                tenant_id=session.tenant_id,
                session_id=session.id,
                role="user",
                content=blocks,
                now=now,
                event_id=event_id,
            )
            received = ReceiveEvent(self._events).execute(
                EventInput(
                    research_task_id=session.id,
                    actor_kind="user",
                    actor_id=str(user.id),
                    type="user.message.received",
                    correlation_id=request_id,
                    event_id=event_id,
                    causal_id=request_id,
                    payload={
                        "message_id": str(message.id),
                        "message_seq": message.seq,
                        "content": blocks,
                    },
                )
            )
            if received.duplicate:
                return message, f"queued-{request_id}"
            if self._audit is not None:
                self._audit.record(
                    tenant_id=user.tenant_id,
                    actor_id=user.id,
                    action=AuditAction.MESSAGE_SENT,
                    resource_type="session",
                    resource_id=session.id,
                    detail={"message_id": str(message.id), "seq": message.seq},
                )
            result = DispatchTaskEvents(self._events, self._runtime).execute(session.id)
            return message, result.run_id or f"queued-{request_id}"
        allocated_run_id = str(Uuid7.new())
        self._sessions.claim_run(
            session.tenant_id,
            session.id,
            now,
            from_states=("idle", "cancelled"),
            stale_before=now - timedelta(seconds=self._run_lease_seconds),
            run_id=allocated_run_id,
        )
        message: Message | None = None
        started = False
        try:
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
                session_kind=session.kind,
                message=RuntimeMessage(id=message.id, seq=message.seq, content=blocks),
                request_id=request_id,
                review_mode=ReviewMode(session.review_mode),
                role=user.role,
                run_id=allocated_run_id,
            )
            run_id = self._runtime.start_run(run_request)
            started = True
            activated = self._sessions.set_active_run(
                session.tenant_id,
                session.id,
                run_id,
                datetime.now(UTC),
                expected_active_run_id=allocated_run_id,
            )
            current = (
                activated
                if activated is not None
                else self._sessions.get(session.tenant_id, session.id)
            )
            lost_claim = (
                current is None
                or current.active_run_id != run_id
                or current.run_state != "running"
            )
            fast_completed = (
                current is not None
                and current.run_state == "idle"
                and current.active_run_id is None
            )
            if lost_claim and not fast_completed:
                self._runtime.cancel(
                    RuntimeCancelRequest(
                        session_id=session.id,
                        tenant_id=session.tenant_id,
                        user_id=user.id,
                        run_id=run_id,
                        request_id=request_id,
                    )
                )
                raise SessionBusy(current.run_state if current is not None else "missing")
        except Exception:
            try:
                if message is not None and not started:
                    self._sessions.delete_message(session.tenant_id, session.id, message.id)
            finally:
                self._sessions.release_run(
                    session.tenant_id,
                    session.id,
                    datetime.now(UTC),
                    run_id=allocated_run_id,
                )
            raise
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
        self._access = SessionAccessGuard(sessions, audit)

    def execute(self, user: User, session_id: UUID) -> Session:
        session = self._access.load(user, session_id)
        self._access.require_write(user, session)
        session.require_writable()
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
        session.require_writable()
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

    def execute(
        self,
        tenant_id: UUID,
        session_id: UUID,
        run_state: str,
        run_id: str | None = None,
        *,
        occurred_at: datetime | None = None,
    ) -> Session | None:
        """Apply a status event only when it belongs to the session's active run.

        Events that name a run must match ``active_run_id``. During a claim window the
        claim records the new run id up front, so redelivered events from a superseded
        run are ignored; an idle session with no active run ignores them as well.
        Only a writable session still ``initializing`` may adopt its first run id.
        Local updates without a run id compare the same observed owner and state.
        A missing session, stale event or lost race returns None.
        """
        if run_state != "initializing_failed" and run_state not in RUN_STATES:
            raise InvalidSessionInput(f"unknown run state: {run_state}")
        session = self._sessions.get(tenant_id, session_id)
        if session is None:
            return None
        if session.kind == "legacy_stage":
            session.require_writable()
        if not self._matches_active_run(session, run_id):
            return None
        now = datetime.now(UTC)
        if run_state == "initializing_failed":
            return self._sessions.set_status(tenant_id, session_id, "initializing_failed", now)
        # Waiting and human confirmation end this turn. Only a new claim
        # can resume work, never a redelivered heartbeat of the paused run.
        if run_state == "running" and session.run_state in ("interrupted", "waiting"):
            return None
        if run_state == "running" and occurred_at is not None:
            # Replaying an old heartbeat does not buy another lease at consumption time.
            if occurred_at.tzinfo is None:
                occurred_at = occurred_at.replace(tzinfo=UTC)
            now = min(occurred_at, now)
        return self._sessions.set_run_state(
            tenant_id,
            session_id,
            run_state,
            now,
            run_id,
            expected_active_run_id=session.active_run_id,
            expected_states=(session.run_state,),
            expected_claimed_at=session.run_claimed_at if session.active_run_id is None else None,
            activate=session.status == "initializing",
        )

    @staticmethod
    def _matches_active_run(session: Session, run_id: str | None) -> bool:
        if run_id is None:
            return True
        if session.active_run_id is not None:
            return session.active_run_id == run_id
        return session.status == "initializing"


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
        session.require_writable()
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
        self._access = SessionAccessGuard(sessions)

    def execute(self, user: User, session_id: UUID, mode: str) -> Session:
        if mode not in REVIEW_MODES:
            raise InvalidSessionInput(f"unknown review mode: {mode}")
        session = self._access.load(user, session_id)
        self._access.require_write(user, session)
        session.require_writable()
        return self._sessions.set_review_mode(
            session.tenant_id, session.id, mode, datetime.now(UTC)
        )


class ResumeInterrupt:
    """Forward a human gate decision to the agent runtime with an idempotency key."""

    def __init__(
        self,
        sessions: SessionRepository,
        runtime: AgentRuntimeGateway,
        audit: AuditSink | None = None,
        events: Any | None = None,
        confirmations: Any | None = None,
    ) -> None:
        self._sessions = sessions
        self._runtime = runtime
        self._audit = audit
        self._events = events
        self._confirmations = confirmations
        self._access = SessionAccessGuard(sessions, audit)

    def execute(
        self,
        user: User,
        session_id: UUID,
        interrupt_id: str,
        action: str,
        args: dict | None,
        idempotency_key: str,
        request_id: str,
        expected_version: int | None = None,
        edits: dict[str, dict] | None = None,
    ) -> str:
        session = self._access.load(user, session_id)
        self._access.require_write(user, session)
        session.require_writable()
        if not idempotency_key or not idempotency_key.strip():
            raise InvalidSessionInput("Idempotency-Key is required")
        try:
            interrupt_action = InterruptAction(action)
        except ValueError as exc:
            raise InvalidSessionInput(f"unknown interrupt action: {action}") from exc
        if (
            interrupt_action == InterruptAction.EDIT
            and not isinstance(args, dict)
            and edits is None
        ):
            raise InvalidSessionInput("edit requires args or edits")
        if args is not None and not isinstance(args, dict):
            raise InvalidSessionInput("args must be an object")
        if edits is not None and (
            not isinstance(edits, dict)
            or any(
                not isinstance(key, str) or not isinstance(value, dict)
                for key, value in edits.items()
            )
        ):
            raise InvalidSessionInput("edits must map tool call ids to objects")
        response = InterruptResponse(action=interrupt_action, args=args, edits=edits)
        existing = self._sessions.find_resume(session.tenant_id, session.id, idempotency_key)
        if session.kind == "research_task" and self._events is not None:
            if self._confirmations is not None:
                decision_request = ConfirmationRequest(
                    session_id=session.id,
                    tenant_id=session.tenant_id,
                    user_id=user.id,
                    expected_version=expected_version if expected_version is not None else 1,
                    decision=ConfirmationDecision(
                        action=interrupt_action.value,
                        response=response.model_dump(mode="json"),
                        idempotency_key=idempotency_key,
                    ),
                )
                try:
                    confirmation, allocated_run_id, claimed = self._confirmations.decide(
                        interrupt_id, decision_request, datetime.now(UTC)
                    )
                except ConfirmationNotFound:
                    # Only old gates without a persisted confirmation may use
                    # accept_interrupt. It checks the current gate under the task lock.
                    pass
                else:
                    if (
                        confirmation.session_id != session.id
                        or confirmation.tenant_id != user.tenant_id
                    ):
                        raise InterruptNotPending(interrupt_id)
                    if not isinstance(claimed, bool):
                        result = DispatchTaskEvents(self._events, self._runtime).deliver(
                            allocated_run_id, claimed
                        )
                        return result.run_id or allocated_run_id
                    if claimed:
                        outbox = self._events.outbox_for_run(allocated_run_id)
                        if outbox is not None and outbox.published_at is not None:
                            # The decision receipt is authoritative. Replaying a
                            # delivered confirmation must not acquire a new run
                            # lease after the next gate has already appeared.
                            return allocated_run_id
                        result = DispatchTaskEvents(self._events, self._runtime).execute(
                            session.id, allocated_run_id
                        )
                        return result.run_id or allocated_run_id

            event_type = (
                "interrupt.rejected"
                if interrupt_action == InterruptAction.REJECT
                else "interrupt.confirmed"
            )
            receipt = self._events.accept_interrupt(
                self._sessions,
                event=EventInput(
                    research_task_id=session.id,
                    actor_kind="user",
                    actor_id=str(user.id),
                    type=event_type,
                    correlation_id=interrupt_id,
                    event_id=f"interrupt:{idempotency_key}",
                    causal_id=session.active_run_id,
                    payload={
                        "interrupt_id": interrupt_id,
                        "idempotency_key": idempotency_key,
                        "response": response.model_dump(mode="json"),
                    },
                ),
                tenant_id=session.tenant_id,
                user_id=user.id,
                interrupt_id=interrupt_id,
                idempotency_key=idempotency_key,
                now=datetime.now(UTC),
                observed_at=session.updated_at,
            )
            if self._audit is not None and existing is None:
                self._audit.record(
                    tenant_id=user.tenant_id,
                    actor_id=user.id,
                    action=AuditAction.REVIEW_DECIDED,
                    outcome=(
                        AuditOutcome.DENIED
                        if interrupt_action == InterruptAction.REJECT
                        else AuditOutcome.SUCCESS
                    ),
                    resource_type="session",
                    resource_id=session.id,
                    detail={"interrupt_id": interrupt_id, "action": interrupt_action.value},
                )
            result = DispatchTaskEvents(self._events, self._runtime).execute(
                session.id, receipt.run_id
            )
            return result.run_id or receipt.run_id
        existing = self._sessions.find_resume(session.tenant_id, session.id, idempotency_key)
        if existing is not None:
            return existing.run_id
        previous_run_id = session.active_run_id
        allocated_run_id = str(Uuid7.new())
        request = RuntimeResumeRequest(
            session_id=session.id,
            tenant_id=session.tenant_id,
            user_id=user.id,
            interrupt_id=interrupt_id,
            idempotency_key=idempotency_key,
            response=InterruptResponse(action=interrupt_action, args=args),
            request_id=request_id,
            run_id=allocated_run_id,
        )
        try:
            self._sessions.claim_run(
                session.tenant_id,
                session.id,
                datetime.now(UTC),
                from_states=("interrupted",),
                run_id=allocated_run_id,
                expected_active_run_id=previous_run_id,
            )
        except SessionBusy as exc:
            existing = self._sessions.find_resume(session.tenant_id, session.id, idempotency_key)
            if existing is not None:
                return existing.run_id
            raise InterruptNotPending(interrupt_id) from exc
        try:
            run_id = self._runtime.resume(request, idempotency_key)
        except Exception:
            self._sessions.restore_interrupted(
                session.tenant_id,
                session.id,
                previous_run_id,
                datetime.now(UTC),
                expected_run_id=allocated_run_id,
            )
            raise
        self._sessions.record_resume(
            tenant_id=session.tenant_id,
            session_id=session.id,
            interrupt_id=interrupt_id,
            idempotency_key=idempotency_key,
            run_id=run_id,
            now=datetime.now(UTC),
        )
        self._sessions.set_active_run(
            session.tenant_id,
            session.id,
            run_id,
            datetime.now(UTC),
            expected_active_run_id=allocated_run_id,
        )
        if self._audit is not None:
            self._audit.record(
                tenant_id=user.tenant_id,
                actor_id=user.id,
                action=AuditAction.REVIEW_DECIDED,
                outcome=(
                    AuditOutcome.DENIED
                    if interrupt_action == InterruptAction.REJECT
                    else AuditOutcome.SUCCESS
                ),
                resource_type="session",
                resource_id=session.id,
                detail={"interrupt_id": interrupt_id, "action": interrupt_action.value},
            )
        return run_id


class StopRun:
    """Cancel the session's active run; streamed partial output is persisted by the consumer."""

    def __init__(
        self,
        sessions: SessionRepository,
        runtime: AgentRuntimeGateway,
        audit: AuditSink | None = None,
        events: StopEventRepository | None = None,
        *,
        run_lease_seconds: int = DEFAULT_RUN_LEASE_SECONDS,
    ) -> None:
        self._sessions = sessions
        self._runtime = runtime
        self._audit = audit
        self._events = events
        self._run_lease_seconds = run_lease_seconds
        self._access = SessionAccessGuard(sessions, audit)

    def execute(self, user: User, session_id: UUID, request_id: str) -> tuple[Session, bool]:
        session = self._access.load(user, session_id)
        self._access.require_write(user, session)
        session.require_writable()
        active = session.run_state in ("running", "interrupted", "waiting")
        now = datetime.now(UTC)
        event_id = None
        if session.kind == "research_task" and self._events is not None:
            target = session.active_run_id if active else None
            received = self._events.accept_stop(
                EventInput(
                    research_task_id=session.id,
                    actor_kind="user",
                    actor_id=str(user.id),
                    type="run.cancel_requested",
                    correlation_id=request_id,
                    event_id=f"cancel:{session.id}:{request_id}",
                    causal_id=target,
                    payload={"run_id": target},
                ),
                local_stop=(
                    (lambda: self._release(session, now))
                    if session.run_state in ("interrupted", "waiting")
                    else None
                ),
            )
            event_id = received.event.event_id
            if target is None and session.run_state != "running":
                return self._sessions.get(session.tenant_id, session.id) or session, False
            if received.duplicate and (target is None or received.event.causal_id != target):
                return session, False
        if not active:
            return session, False
        # A missing id is a wildcard in the runtime registry. A wait without
        # an owner can only be stopped locally, never by targeting the session.
        cancelled = False
        if session.active_run_id is not None:
            cancelled = self._runtime.cancel(
                RuntimeCancelRequest(
                    session_id=session.id,
                    tenant_id=session.tenant_id,
                    user_id=user.id,
                    run_id=session.active_run_id,
                    request_id=request_id,
                )
            )
        if not cancelled:
            # A negative reply also means the preallocated run may still be
            # starting. Keep it as owner until a status arrives or its lease expires.
            if session.run_state == "running" and (
                not MainRunPolicy.lease_expired(
                    session.run_claimed_at or session.updated_at, now, self._run_lease_seconds
                )
                or self._events is not None and self._events.has_pending_run(session.active_run_id)
            ):
                return self._sessions.get(session.tenant_id, session.id) or session, False
            released = self._release(session, now)
            if released is None:
                current = self._sessions.get(session.tenant_id, session.id)
                return current or session, False
            return released, False
        if self._audit is not None:
            self._audit.record(
                tenant_id=user.tenant_id,
                actor_id=user.id,
                action=AuditAction.RUN_STOPPED,
                event_id=event_id,
                resource_type="session",
                resource_id=session.id,
                detail={"run_id": session.active_run_id},
            )
        return session, cancelled

    def _release(self, session: Session, now: datetime) -> Session | None:
        return self._sessions.set_run_state(
            session.tenant_id,
            session.id,
            "cancelled",
            now,
            expected_active_run_id=session.active_run_id,
            expected_states=(session.run_state,),
            expected_claimed_at=session.run_claimed_at,
            expected_updated_at=session.updated_at if session.run_claimed_at is None else None,
        )


class RecordToolCall:
    """Consumer-side use case: persist review and execution events as ToolCall rows."""

    def __init__(self, sessions: SessionRepository) -> None:
        self._sessions = sessions

    def _require_writable(self, tenant_id: UUID, session_id: UUID) -> None:
        session = self._sessions.get(tenant_id, session_id)
        if session is None:
            raise SessionNotFound(str(session_id))
        session.require_writable()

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
        self._require_writable(tenant_id, session_id)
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
        self._require_writable(tenant_id, session_id)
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
        self._require_writable(tenant_id, session_id)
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


class ListPendingConfirmations:
    """Restores durable human gates when the transient event stream is unavailable."""

    def __init__(self, sessions: SessionAccessGuard, confirmations: Any) -> None:
        self._sessions = sessions
        self._confirmations = confirmations

    def execute(self, user: User, session_id: UUID) -> list[Any]:
        self._sessions.load(user, session_id)
        return self._confirmations.list_pending(session_id)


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
    ) -> AsyncGenerator[tuple[str, SSEEvent] | None, None]:
        session = GetSession(self._sessions, self._audit).execute(user, session_id)
        cursor = EventCursor(after_id)
        return self._events.read_after(session.id, cursor.value, block_ms)


__all__ = [
    "ArchiveSession",
    "CreateSession",
    "GetLineage",
    "GetSession",
    "InvalidSessionInput",
    "ListPendingConfirmations",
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
