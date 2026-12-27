from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from application.identity.model import User
from application.session.model import (
    InvalidSessionInput,
    Message,
    ResumeRecord,
    Session,
    SessionBusy,
    SessionForbidden,
    SessionNotWritable,
    ToolCall,
)
from application.session.use_case import (
    CreateSession,
    RecordToolCall,
    ResumeInterrupt,
    SendMessage,
    SetReviewMode,
)
from sextans.contracts import (
    InterruptAction,
    RuntimeResumeRequest,
    RuntimeRunRequest,
)

NOW = datetime(2026, 1, 1, tzinfo=UTC)


class InMemorySessions:
    def __init__(self) -> None:
        self.sessions: dict[UUID, Session] = {}
        self.messages: list[Message] = []
        self.tool_calls: dict[tuple[UUID, str], ToolCall] = {}
        self.resumes: dict[tuple[UUID, str], tuple[str, str]] = {}

    def add(self, session: Session) -> None:
        self.sessions[session.id] = session

    def get(self, tenant_id: UUID, session_id: UUID) -> Session | None:
        session = self.sessions.get(session_id)
        if session is None or session.tenant_id != tenant_id:
            return None
        return session

    def list_for_user(self, tenant_id: UUID, user_id: UUID, include_all: bool) -> list[Session]:
        return [
            s
            for s in self.sessions.values()
            if s.tenant_id == tenant_id and (include_all or s.user_id == user_id)
        ]

    def claim_run(
        self,
        tenant_id: UUID,
        session_id: UUID,
        now: datetime,
        from_states: tuple[str, ...] = ("idle",),
        stale_before: datetime | None = None,
        run_id: str | None = None,
        *,
        expected_active_run_id: str | None = None,
    ) -> Session:
        session = self.sessions[session_id]
        stale = (
            stale_before is not None
            and session.run_state == "running"
            and (session.run_claimed_at is None or session.run_claimed_at < stale_before)
        )
        claimable = (
            session.run_state in from_states and session.active_run_id == expected_active_run_id
        )
        if session.kind != "research_task" or not (claimable or stale):
            raise SessionBusy(session.run_state)
        updated = Session(
            **{
                **session.__dict__,
                "run_state": "running",
                "active_run_id": run_id,
                "run_claimed_at": now,
                "updated_at": now,
            }
        )
        self.sessions[session_id] = updated
        return updated

    def set_active_run(
        self,
        tenant_id: UUID,
        session_id: UUID,
        run_id: str,
        now: datetime,
        *,
        expected_active_run_id: str | None = None,
    ) -> Session | None:
        session = self.sessions[session_id]
        if session.run_state != "running" or session.active_run_id != expected_active_run_id:
            return None
        updated = Session(
            **{**session.__dict__, "active_run_id": run_id, "updated_at": now}
        )
        self.sessions[session_id] = updated
        return updated

    def release_run(
        self,
        tenant_id: UUID,
        session_id: UUID,
        now: datetime,
        *,
        run_id: str | None,
    ) -> Session | None:
        session = self.sessions[session_id]
        if run_id is None or session.active_run_id != run_id or session.run_state != "running":
            return None
        updated = Session(
            **{**session.__dict__, "run_state": "idle", "active_run_id": None, "updated_at": now}
        )
        self.sessions[session_id] = updated
        return updated

    def set_run_state(
        self,
        tenant_id: UUID,
        session_id: UUID,
        run_state: str,
        now: datetime,
        run_id: str | None = None,
        *,
        expected_active_run_id: str | None,
        expected_states: tuple[str, ...],
        expected_claimed_at: datetime | None = None,
        expected_updated_at: datetime | None = None,
        activate: bool = False,
    ) -> Session | None:
        session = self.sessions.get(session_id)
        if session is None or session.kind != "research_task":
            return None
        if activate and session.status != "initializing":
            return None
        if session.active_run_id != expected_active_run_id:
            return None
        if session.run_state not in expected_states:
            return None
        if (
            expected_claimed_at is not None or expected_updated_at is not None
        ) and session.run_claimed_at != expected_claimed_at:
            return None
        if expected_updated_at is not None and session.updated_at != expected_updated_at:
            return None
        if run_state == "idle":
            active = None
        elif run_id is not None:
            active = run_id
        else:
            active = session.active_run_id
        updated = Session(
            **{
                **session.__dict__,
                "run_state": run_state,
                "status": "active" if activate else session.status,
                "active_run_id": active,
                "run_claimed_at": now if run_state == "running" else None,
                "updated_at": now,
            }
        )
        self.sessions[session_id] = updated
        return updated

    def restore_interrupted(
        self,
        tenant_id: UUID,
        session_id: UUID,
        active_run_id: str | None,
        now: datetime,
        *,
        expected_run_id: str | None,
    ) -> Session | None:
        session = self.sessions[session_id]
        if (
            expected_run_id is None
            or session.active_run_id != expected_run_id
            or session.run_state != "running"
        ):
            return None
        updated = replace(
            session,
            run_state="interrupted",
            active_run_id=active_run_id,
            run_claimed_at=None,
            updated_at=now,
        )
        self.sessions[session_id] = updated
        return updated

    def find_resume(
        self, tenant_id: UUID, session_id: UUID, idempotency_key: str
    ) -> ResumeRecord | None:
        existing = self.resumes.get((session_id, idempotency_key))
        if existing is None:
            return None
        return ResumeRecord(interrupt_id=existing[0], run_id=existing[1])

    def record_resume(
        self,
        *,
        tenant_id: UUID,
        session_id: UUID,
        interrupt_id: str,
        idempotency_key: str,
        run_id: str,
        now: datetime,
    ) -> None:
        self.resumes.setdefault((session_id, idempotency_key), (interrupt_id, run_id))

    def append_message(
        self,
        *,
        tenant_id,
        session_id,
        role,
        content,
        now,
        event_id=None,
        status="completed",
        stream_id=None,
    ) -> Message:
        seq = max((m.seq for m in self.messages if m.session_id == session_id), default=0) + 1
        message = Message(
            id=uuid4(),
            tenant_id=tenant_id,
            session_id=session_id,
            seq=seq,
            role=role,
            content=content,
            created_at=now,
            event_id=event_id,
            status=status,
        )
        self.messages.append(message)
        if stream_id is not None:
            session = self.sessions[session_id]
            self.sessions[session_id] = Session(
                **{**session.__dict__, "last_event_id": stream_id}
            )
        return message

    def list_messages(self, tenant_id: UUID, session_id: UUID) -> list[Message]:
        return [m for m in self.messages if m.session_id == session_id]

    def delete_message(self, tenant_id: UUID, session_id: UUID, message_id: UUID) -> None:
        self.messages = [
            m
            for m in self.messages
            if not (m.id == message_id and m.session_id == session_id and m.tenant_id == tenant_id)
        ]

    def set_review_mode(
        self, tenant_id: UUID, session_id: UUID, mode: str, now: datetime
    ) -> Session:
        session = self.sessions[session_id]
        updated = Session(**{**session.__dict__, "review_mode": mode, "updated_at": now})
        self.sessions[session_id] = updated
        return updated

    def record_tool_call_review(
        self,
        *,
        tenant_id,
        session_id,
        tool_call_id,
        tool_name,
        mcp_server,
        input,
        decision,
        reason,
        now,
    ) -> ToolCall:
        key = (session_id, tool_call_id)
        existing = self.tool_calls.get(key)
        tool_call = ToolCall(
            id=existing.id if existing else uuid4(),
            tenant_id=tenant_id,
            session_id=session_id,
            tool_call_id=tool_call_id,
            mcp_server=mcp_server,
            tool_name=tool_name,
            input=input,
            status="error" if decision == "deny" else "pending",
            created_at=existing.created_at if existing else now,
            review_result=decision,
            review_reason=reason,
        )
        self.tool_calls[key] = tool_call
        return tool_call

    def record_tool_call_started(
        self,
        *,
        tenant_id,
        session_id,
        tool_call_id,
        tool_name,
        mcp_server,
        input,
        review_result,
        now,
    ) -> ToolCall:
        key = (session_id, tool_call_id)
        existing = self.tool_calls.get(key)
        tool_call = ToolCall(
            id=existing.id if existing else uuid4(),
            tenant_id=tenant_id,
            session_id=session_id,
            tool_call_id=tool_call_id,
            mcp_server=mcp_server,
            tool_name=tool_name,
            input=input,
            status="pending",
            created_at=existing.created_at if existing else now,
            review_result=review_result,
            review_reason=existing.review_reason if existing else None,
        )
        self.tool_calls[key] = tool_call
        return tool_call

    def record_tool_call_completed(
        self,
        *,
        tenant_id,
        session_id,
        tool_call_id,
        tool_name,
        status,
        output,
        error,
        duration_ms,
        review_result,
        now,
    ) -> ToolCall:
        key = (session_id, tool_call_id)
        existing = self.tool_calls.get(key)
        tool_call = ToolCall(
            id=existing.id if existing else uuid4(),
            tenant_id=tenant_id,
            session_id=session_id,
            tool_call_id=tool_call_id,
            mcp_server=existing.mcp_server if existing else "unknown",
            tool_name=tool_name,
            input=existing.input if existing else {},
            status=status,
            created_at=existing.created_at if existing else now,
            output=output,
            error=error,
            duration_ms=duration_ms,
            review_result=review_result,
            review_reason=existing.review_reason if existing else None,
        )
        self.tool_calls[key] = tool_call
        return tool_call


class FakeAudit:
    def __init__(self) -> None:
        self.entries: list[dict] = []

    def record(self, **kwargs) -> None:
        self.entries.append(kwargs)


class FakeRuntime:
    def __init__(self) -> None:
        self.requests: list[RuntimeRunRequest] = []
        self.resumes: list[tuple[RuntimeResumeRequest, str]] = []

    def start_run(self, request: RuntimeRunRequest) -> str:
        self.requests.append(request)
        return "run-1"

    def resume(self, request: RuntimeResumeRequest, idempotency_key: str) -> str:
        self.resumes.append((request, idempotency_key))
        return "run-2"


class TestReviewUseCases:
    def make_user(self, role: str = "member", tenant_id: UUID | None = None) -> User:
        return User(
            id=uuid4(),
            tenant_id=tenant_id or uuid4(),
            username="demo",
            role=role,
            password_hash="hash",
        )

    def test_new_session_defaults_to_auto_review_mode(self) -> None:
        repo = InMemorySessions()
        session = CreateSession(repo).execute(self.make_user())
        assert session.review_mode == "auto"

    def test_set_review_mode_toggles_and_persists(self) -> None:
        repo = InMemorySessions()
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        updated = SetReviewMode(repo).execute(user, session.id, "manual")
        assert updated.review_mode == "manual"
        assert repo.get(user.tenant_id, session.id).review_mode == "manual"
        back = SetReviewMode(repo).execute(user, session.id, "auto")
        assert back.review_mode == "auto"

    def test_set_review_mode_validates_mode_role_and_status(self) -> None:
        repo = InMemorySessions()
        owner = self.make_user()
        session = CreateSession(repo).execute(owner)
        with pytest.raises(InvalidSessionInput):
            SetReviewMode(repo).execute(owner, session.id, "turbo")
        viewer = self.make_user(role="viewer", tenant_id=owner.tenant_id)
        with pytest.raises(SessionForbidden):
            SetReviewMode(repo).execute(viewer, session.id, "manual")
        repo.sessions[session.id] = Session(**{**session.__dict__, "status": "archived"})
        with pytest.raises(SessionNotWritable):
            SetReviewMode(repo).execute(owner, session.id, "manual")

    def test_send_message_forwards_review_mode_to_runtime(self) -> None:
        repo = InMemorySessions()
        runtime = FakeRuntime()
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        SetReviewMode(repo).execute(user, session.id, "manual")
        SendMessage(repo, runtime).execute(user, session.id, "hi", "req-1")
        assert runtime.requests[0].review_mode.value == "manual"

    def test_resume_interrupt_forwards_idempotency_key_and_response(self) -> None:
        repo = InMemorySessions()
        runtime = FakeRuntime()
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        repo.sessions[session.id] = Session(**{**session.__dict__, "run_state": "interrupted"})
        run_id = ResumeInterrupt(repo, runtime).execute(
            user,
            session.id,
            "gate-1",
            action="edit",
            args={"top_k": 3},
            idempotency_key="idem-1",
            request_id="req-2",
        )
        assert run_id == "run-2"
        request, key = runtime.resumes[0]
        assert key == "idem-1"
        assert request.interrupt_id == "gate-1"
        assert request.idempotency_key == "idem-1"
        assert request.response.action == InterruptAction.EDIT
        assert request.response.args == {"top_k": 3}
        assert request.tenant_id == user.tenant_id
        assert request.user_id == user.id

    def test_resume_interrupt_validates_input_role_and_status(self) -> None:
        repo = InMemorySessions()
        runtime = FakeRuntime()
        owner = self.make_user()
        session = CreateSession(repo).execute(owner)
        use_case = ResumeInterrupt(repo, runtime)

        with pytest.raises(InvalidSessionInput):
            use_case.execute(owner, session.id, "gate-1", "confirm", None, "", "req")
        with pytest.raises(InvalidSessionInput):
            use_case.execute(owner, session.id, "gate-1", "approve", None, "idem", "req")
        with pytest.raises(InvalidSessionInput):
            use_case.execute(owner, session.id, "gate-1", "edit", None, "idem", "req")
        viewer = self.make_user(role="viewer", tenant_id=owner.tenant_id)
        with pytest.raises(SessionForbidden):
            use_case.execute(viewer, session.id, "gate-1", "confirm", None, "idem", "req")
        repo.sessions[session.id] = Session(**{**session.__dict__, "status": "archived"})
        with pytest.raises(SessionNotWritable):
            use_case.execute(owner, session.id, "gate-1", "confirm", None, "idem", "req")

    @pytest.mark.parametrize(
        ("action", "args", "expected_outcome"),
        [
            ("confirm", None, "success"),
            ("edit", {"top_k": 3}, "success"),
            ("reject", None, "denied"),
        ],
    )
    def test_resume_interrupt_audits_human_decision_with_actor(
        self,
        action: str, args: dict | None, expected_outcome: str
    ) -> None:
        repo = InMemorySessions()
        runtime = FakeRuntime()
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        repo.sessions[session.id] = Session(**{**session.__dict__, "run_state": "interrupted"})
        audit = FakeAudit()

        ResumeInterrupt(repo, runtime, audit=audit).execute(
            user,
            session.id,
            "gate-1",
            action=action,
            args=args,
            idempotency_key="idem-1",
            request_id="req-2",
        )

        assert len(audit.entries) == 1
        entry = audit.entries[0]
        assert entry["tenant_id"] == user.tenant_id
        assert entry["actor_id"] == user.id
        assert entry["action"] == "review.decided"
        assert entry["outcome"] == expected_outcome
        assert entry["resource_type"] == "session"
        assert entry["resource_id"] == session.id
        assert entry["detail"] == {"interrupt_id": "gate-1", "action": action}

    def test_resume_interrupt_does_not_audit_when_runtime_resume_fails(self) -> None:
        repo = InMemorySessions()
        runtime = FakeRuntime()

        def fail_resume(_request, _key):
            raise RuntimeError("down")

        runtime.resume = fail_resume
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        repo.sessions[session.id] = Session(**{**session.__dict__, "run_state": "interrupted"})
        audit = FakeAudit()

        with pytest.raises(RuntimeError):
            ResumeInterrupt(repo, runtime, audit=audit).execute(
                user, session.id, "gate-1", "confirm", None, "idem-1", "req-2"
            )
        assert audit.entries == []

    def test_record_tool_call_use_case_upserts_review_and_completion(self) -> None:
        repo = InMemorySessions()
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        use_case = RecordToolCall(repo)
        reviewed = use_case.review_decided(
            tenant_id=user.tenant_id,
            session_id=session.id,
            tool_call_id="call-1",
            tool_name="search_compounds",
            mcp_server="compound",
            input={"query": "x"},
            decision="escalate",
            reason="需您确认",
            now=NOW,
        )
        assert reviewed.review_result == "escalate"
        started = use_case.started(
            tenant_id=user.tenant_id,
            session_id=session.id,
            tool_call_id="call-1",
            tool_name="search_compounds",
            mcp_server="compound",
            input={"query": "x", "top_k": 3},
            review_result="escalate",
            now=NOW,
        )
        assert started.id == reviewed.id
        assert started.input == {"query": "x", "top_k": 3}
        completed = use_case.completed(
            tenant_id=user.tenant_id,
            session_id=session.id,
            tool_call_id="call-1",
            tool_name="search_compounds",
            status="success",
            output={"ok": True},
            error=None,
            duration_ms=12,
            review_result="escalate",
            now=NOW,
        )
        assert completed.id == reviewed.id
        assert completed.status == "success"
        assert completed.output == {"ok": True}
        assert completed.duration_ms == 12

    def test_tool_call_rejects_unknown_status_and_review_result(self) -> None:
        with pytest.raises(InvalidSessionInput):
            ToolCall(
                id=uuid4(),
                tenant_id=uuid4(),
                session_id=uuid4(),
                tool_call_id="c1",
                mcp_server="compound",
                tool_name="search_compounds",
                input={},
                status="running",
                created_at=NOW,
            )
        with pytest.raises(InvalidSessionInput):
            ToolCall(
                id=uuid4(),
                tenant_id=uuid4(),
                session_id=uuid4(),
                tool_call_id="c1",
                mcp_server="compound",
                tool_name="search_compounds",
                input={},
                status="pending",
                created_at=NOW,
                review_result="maybe",
            )
