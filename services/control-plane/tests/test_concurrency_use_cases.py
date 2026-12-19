from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from adapter.runtime.client import RuntimeUnavailable
from application.identity.model import User
from application.session.model import (
    InvalidSessionInput,
    Message,
    Session,
    SessionBusy,
    SessionForbidden,
)
from application.session.use_case import (
    CreateSession,
    RecordAssistantMessage,
    RecordSessionStatus,
    ResumeInterrupt,
    SendMessage,
    StopRun,
)
from sextans_contracts import (
    InterruptAction,
    RuntimeCancelRequest,
    RuntimeResumeRequest,
    RuntimeRunRequest,
)

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def make_user(role: str = "member", tenant_id: UUID | None = None) -> User:
    return User(
        id=uuid4(),
        tenant_id=tenant_id or uuid4(),
        username="demo",
        role=role,
        password_hash="hash",
    )


class InMemorySessions:
    def __init__(self) -> None:
        self.sessions: dict[UUID, Session] = {}
        self.messages: list[Message] = []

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

    def archive(self, tenant_id: UUID, session_id: UUID, now: datetime) -> Session:
        session = self.sessions[session_id]
        updated = replace(session, status="archived", updated_at=now)
        self.sessions[session_id] = updated
        return updated

    def claim_run(
        self,
        tenant_id: UUID,
        session_id: UUID,
        now: datetime,
        from_states: tuple[str, ...] = ("idle",),
    ) -> Session:
        session = self.sessions[session_id]
        if session.run_state not in from_states:
            raise SessionBusy(session.run_state)
        updated = replace(session, run_state="running", updated_at=now)
        self.sessions[session_id] = updated
        return updated

    def set_active_run(
        self, tenant_id: UUID, session_id: UUID, run_id: str, now: datetime
    ) -> Session:
        updated = replace(self.sessions[session_id], active_run_id=run_id, updated_at=now)
        self.sessions[session_id] = updated
        return updated

    def release_run(self, tenant_id: UUID, session_id: UUID, now: datetime) -> Session:
        updated = replace(
            self.sessions[session_id], run_state="idle", active_run_id=None, updated_at=now
        )
        self.sessions[session_id] = updated
        return updated

    def set_run_state(
        self, tenant_id: UUID, session_id: UUID, run_state: str, now: datetime
    ) -> Session | None:
        session = self.sessions.get(session_id)
        if session is None:
            return None
        active = None if run_state == "idle" else session.active_run_id
        updated = replace(session, run_state=run_state, active_run_id=active, updated_at=now)
        self.sessions[session_id] = updated
        return updated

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
        if event_id is not None:
            existing = next((m for m in self.messages if m.event_id == event_id), None)
            if existing is not None:
                return existing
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
            self.sessions[session_id] = replace(
                self.sessions[session_id], last_event_id=stream_id
            )
        return message

    def list_messages(self, tenant_id: UUID, session_id: UUID) -> list[Message]:
        return sorted(
            (m for m in self.messages if m.session_id == session_id and m.tenant_id == tenant_id),
            key=lambda m: m.seq,
        )

    def delete_message(self, tenant_id: UUID, session_id: UUID, message_id: UUID) -> None:
        self.messages = [
            m
            for m in self.messages
            if not (m.id == message_id and m.session_id == session_id and m.tenant_id == tenant_id)
        ]


class FakeRuntime:
    def __init__(self, fail_start: bool = False, cancel_result: bool = True) -> None:
        self.requests: list[RuntimeRunRequest] = []
        self.resumes: list[RuntimeResumeRequest] = []
        self.cancels: list[RuntimeCancelRequest] = []
        self.fail_start = fail_start
        self.cancel_result = cancel_result

    def start_run(self, request: RuntimeRunRequest) -> str:
        if self.fail_start:
            raise RuntimeUnavailable("down")
        self.requests.append(request)
        return "run-1"

    def resume(self, request: RuntimeResumeRequest, idempotency_key: str) -> str:
        self.resumes.append(request)
        return "run-2"

    def cancel(self, request: RuntimeCancelRequest) -> bool:
        self.cancels.append(request)
        return self.cancel_result


def test_second_message_while_running_is_rejected_with_busy() -> None:
    repo = InMemorySessions()
    runtime = FakeRuntime()
    user = make_user()
    session = CreateSession(repo).execute(user)
    use_case = SendMessage(repo, runtime)

    first, run_id = use_case.execute(user, session.id, "第一条", "req-1")
    assert run_id == "run-1"
    assert repo.sessions[session.id].run_state == "running"
    assert repo.sessions[session.id].active_run_id == "run-1"

    with pytest.raises(SessionBusy) as busy:
        use_case.execute(user, session.id, "第二条", "req-2")
    assert busy.value.run_state == "running"
    assert len(runtime.requests) == 1
    assert [m.seq for m in repo.list_messages(user.tenant_id, session.id)] == [first.seq]


def test_runtime_failure_releases_run_lock_and_leaves_no_orphan_message() -> None:
    repo = InMemorySessions()
    user = make_user()
    session = CreateSession(repo).execute(user)
    failing = SendMessage(repo, FakeRuntime(fail_start=True))
    with pytest.raises(RuntimeUnavailable):
        failing.execute(user, session.id, "第一条", "req-1")
    assert repo.sessions[session.id].run_state == "idle"
    assert repo.sessions[session.id].active_run_id is None
    assert repo.list_messages(user.tenant_id, session.id) == []

    message, run_id = SendMessage(repo, FakeRuntime()).execute(user, session.id, "重发", "req-2")
    assert run_id == "run-1"
    assert message.seq == 1
    assert [m.content for m in repo.list_messages(user.tenant_id, session.id)] == [
        [{"type": "text", "text": "重发"}]
    ]


def test_session_title_and_message_content_respect_configured_limits() -> None:
    repo = InMemorySessions()
    user = make_user()
    with pytest.raises(InvalidSessionInput):
        CreateSession(repo, max_title_length=5).execute(user, title="123456")
    session = CreateSession(repo, max_title_length=5).execute(user, title="12345")
    assert session.title == "12345"

    limited = SendMessage(repo, FakeRuntime(), max_message_length=5)
    with pytest.raises(InvalidSessionInput):
        limited.execute(user, session.id, "123456", "req-1")
    with pytest.raises(InvalidSessionInput):
        limited.execute(
            user,
            session.id,
            [{"type": "text", "text": "123"}, {"type": "text", "text": "456"}],
            "req-1",
        )
    message, _ = limited.execute(user, session.id, "12345", "req-1")
    assert message.seq == 1


def test_interrupted_session_rejects_new_message_until_resolved() -> None:
    repo = InMemorySessions()
    user = make_user()
    session = CreateSession(repo).execute(user)
    repo.set_run_state(user.tenant_id, session.id, "interrupted", NOW)
    with pytest.raises(SessionBusy):
        SendMessage(repo, FakeRuntime()).execute(user, session.id, "继续", "req-1")


def test_stop_run_cancels_active_run_and_returns_to_idle_via_status() -> None:
    repo = InMemorySessions()
    runtime = FakeRuntime()
    user = make_user()
    session = CreateSession(repo).execute(user)
    SendMessage(repo, runtime).execute(user, session.id, "开始", "req-1")

    stopped, cancelled = StopRun(repo, runtime).execute(user, session.id, "req-stop")
    assert cancelled is True
    assert stopped.run_state == "running"
    assert runtime.cancels[0].run_id == "run-1"
    assert runtime.cancels[0].session_id == session.id

    RecordSessionStatus(repo).execute(user.tenant_id, session.id, "idle")
    assert repo.sessions[session.id].run_state == "idle"
    assert repo.sessions[session.id].active_run_id is None
    _, cancelled_again = StopRun(repo, runtime).execute(user, session.id, "req-stop-2")
    assert cancelled_again is False
    assert len(runtime.cancels) == 1


def test_stop_run_requires_write_permission() -> None:
    repo = InMemorySessions()
    owner = make_user()
    viewer = make_user(role="viewer", tenant_id=owner.tenant_id)
    session = CreateSession(repo).execute(owner)
    with pytest.raises(SessionForbidden):
        StopRun(repo, FakeRuntime()).execute(viewer, session.id, "req-1")


def test_cancelled_message_is_persisted_with_status_and_stream_cursor() -> None:
    repo = InMemorySessions()
    user = make_user()
    session = CreateSession(repo).execute(user)
    message = RecordAssistantMessage(repo).execute(
        user.tenant_id,
        session.id,
        [{"type": "text", "text": "部分输出"}],
        "evt-1",
        status="cancelled",
        stream_id="1700000000000-0",
    )
    assert message.status == "cancelled"
    assert message.role == "assistant"
    assert repo.sessions[session.id].last_event_id == "1700000000000-0"


def test_record_session_status_rejects_unknown_state() -> None:
    repo = InMemorySessions()
    with pytest.raises(InvalidSessionInput):
        RecordSessionStatus(repo).execute(uuid4(), uuid4(), "bogus")


def test_record_session_status_ignores_events_from_another_run() -> None:
    repo = InMemorySessions()
    runtime = FakeRuntime()
    user = make_user()
    session = CreateSession(repo).execute(user)
    SendMessage(repo, runtime).execute(user, session.id, "开始", "req-1")

    RecordSessionStatus(repo).execute(user.tenant_id, session.id, "idle", run_id="run-0")
    assert repo.sessions[session.id].run_state == "running"
    assert repo.sessions[session.id].active_run_id == "run-1"

    RecordSessionStatus(repo).execute(user.tenant_id, session.id, "idle", run_id="run-1")
    assert repo.sessions[session.id].run_state == "idle"
    assert repo.sessions[session.id].active_run_id is None


def test_resume_marks_session_running_again() -> None:
    repo = InMemorySessions()
    runtime = FakeRuntime()
    user = make_user()
    session = CreateSession(repo).execute(user)
    SendMessage(repo, runtime).execute(user, session.id, "开始", "req-1")
    RecordSessionStatus(repo).execute(user.tenant_id, session.id, "interrupted")

    run_id = ResumeInterrupt(repo, runtime).execute(
        user, session.id, "gate-1", InterruptAction.CONFIRM.value, None, "idem-1", "req-2"
    )
    assert run_id == "run-2"
    assert repo.sessions[session.id].run_state == "running"
    assert repo.sessions[session.id].active_run_id == "run-2"
