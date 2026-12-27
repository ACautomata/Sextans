from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from adapter.runtime.client import RuntimeUnavailable
from application.identity.model import User
from application.session.model import (
    HistoricalSessionReadOnly,
    InterruptNotPending,
    InvalidSessionInput,
    Message,
    ResumeRecord,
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
from sextans.contracts import (
    InterruptAction,
    RuntimeCancelRequest,
    RuntimeResumeRequest,
    RuntimeRunRequest,
)
from testsupport.run_state import InMemoryRunState

NOW = datetime(2026, 1, 1, tzinfo=UTC)


class InMemorySessions:
    def __init__(self) -> None:
        self.sessions: dict[UUID, Session] = {}
        self.set_run_state = InMemoryRunState(self.sessions).set_run_state
        self.messages: list[Message] = []
        self.resumes: dict[tuple[UUID, str], ResumeRecord] = {}
        self.fail_append = False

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

    def set_status(
        self, tenant_id: UUID, session_id: UUID, status: str, now: datetime
    ) -> Session | None:
        session = self.sessions.get(session_id)
        if session is None or session.tenant_id != tenant_id:
            return None
        updated = replace(session, status=status, updated_at=now)
        self.sessions[session_id] = updated
        return updated

    def archive(self, tenant_id: UUID, session_id: UUID, now: datetime) -> Session:
        session = self.sessions[session_id]
        updated = replace(session, status="archived", updated_at=now)
        self.sessions[session_id] = updated
        return updated

    def reopen_handoff_initialization(
        self, tenant_id: UUID, session_id: UUID, now: datetime
    ) -> Session | None:
        session = self.sessions.get(session_id)
        if session is None or session.tenant_id != tenant_id:
            return None
        updated = replace(session, status="initializing", last_run_id=None, updated_at=now)
        self.sessions[session_id] = updated
        return updated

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
        updated = replace(
            session,
            run_state="running",
            active_run_id=run_id,
            last_run_id=run_id if run_id is not None else session.last_run_id,
            run_claimed_at=now,
            updated_at=now,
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
        updated = replace(session, active_run_id=run_id, run_claimed_at=now, updated_at=now)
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
        updated = replace(
            session, run_state="idle", active_run_id=None, run_claimed_at=None, updated_at=now
        )
        self.sessions[session_id] = updated
        return updated

    def find_resume(
        self, tenant_id: UUID, session_id: UUID, idempotency_key: str
    ) -> ResumeRecord | None:
        return self.resumes.get((session_id, idempotency_key))

    def record_resume(
        self,
        *,
        tenant_id: UUID,
        session_id: UUID,
        interrupt_id: str,
        idempotency_key: str,
        fingerprint: str,
        run_id: str,
        now: datetime,
    ) -> None:
        self.resumes.setdefault(
            (session_id, idempotency_key), ResumeRecord(interrupt_id, run_id, fingerprint)
        )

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
        if self.fail_append:
            raise RuntimeError("append failed")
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
            self.sessions[session_id] = replace(self.sessions[session_id], last_event_id=stream_id)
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
    def __init__(
        self,
        fail_start: bool = False,
        cancel_result: bool = True,
        fail_resume: bool = False,
    ) -> None:
        self.requests: list[RuntimeRunRequest] = []
        self.resumes: list[RuntimeResumeRequest] = []
        self.cancels: list[RuntimeCancelRequest] = []
        self.fail_start = fail_start
        self.cancel_result = cancel_result
        self.fail_resume = fail_resume
        self.on_resume = None

    def start_run(self, request: RuntimeRunRequest) -> str:
        if self.fail_start:
            raise RuntimeUnavailable("down")
        self.requests.append(request)
        return "run-1"

    def resume(self, request: RuntimeResumeRequest, idempotency_key: str) -> str:
        self.resumes.append(request)
        if self.on_resume is not None:
            self.on_resume()
        if self.fail_resume:
            raise RuntimeUnavailable("down")
        return "run-2"

    def cancel(self, request: RuntimeCancelRequest) -> bool:
        self.cancels.append(request)
        return self.cancel_result


class ClaimObservingRuntime:
    def __init__(
        self,
        sessions: InMemorySessions,
        session_id: UUID,
        seen: list[tuple[str | None, str | None]],
    ) -> None:
        self.sessions = sessions
        self.session_id = session_id
        self.seen = seen

    def start_run(self, request: RuntimeRunRequest) -> str:
        session = self.sessions.sessions[self.session_id]
        self.seen.append((session.active_run_id, request.run_id))
        return "run-1"


class RacingStopRuntime:
    def __init__(self, sessions: InMemorySessions, session_id: UUID) -> None:
        self.sessions = sessions
        self.session_id = session_id
        self.cancels: list[RuntimeCancelRequest] = []

    def cancel(self, request: RuntimeCancelRequest) -> bool:
        self.cancels.append(request)
        self.sessions.sessions[self.session_id] = replace(
            self.sessions.sessions[self.session_id],
            run_state="running",
            active_run_id="run-new",
            run_claimed_at=NOW,
        )
        return False


class RacingFailRuntime:
    def __init__(self, sessions: InMemorySessions, session_id: UUID) -> None:
        self.sessions = sessions
        self.session_id = session_id

    def start_run(self, request: RuntimeRunRequest) -> str:
        self.sessions.sessions[self.session_id] = replace(
            self.sessions.sessions[self.session_id],
            run_state="running",
            active_run_id="run-new",
            run_claimed_at=NOW,
        )
        raise RuntimeUnavailable("down")


class LostClaimRuntime:
    def __init__(self, sessions: InMemorySessions, session_id: UUID) -> None:
        self.sessions = sessions
        self.session_id = session_id
        self.requests: list[RuntimeRunRequest] = []
        self.cancels: list[RuntimeCancelRequest] = []

    def start_run(self, request: RuntimeRunRequest) -> str:
        self.requests.append(request)
        self.sessions.sessions[self.session_id] = replace(
            self.sessions.sessions[self.session_id],
            run_state="cancelled",
            active_run_id=None,
            run_claimed_at=None,
        )
        return "run-1"

    def cancel(self, request: RuntimeCancelRequest) -> bool:
        self.cancels.append(request)
        return True


class TestConcurrencyUseCases:
    def make_user(self, role: str = "member", tenant_id: UUID | None = None) -> User:
        return User(
            id=uuid4(),
            tenant_id=tenant_id or uuid4(),
            username="demo",
            role=role,
            password_hash="hash",
        )

    def test_second_message_while_running_is_rejected_with_busy(self) -> None:
        repo = InMemorySessions()
        runtime = FakeRuntime()
        user = self.make_user()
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

    def test_runtime_failure_releases_run_lock_and_leaves_no_orphan_message(self) -> None:
        repo = InMemorySessions()
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        failing = SendMessage(repo, FakeRuntime(fail_start=True))
        with pytest.raises(RuntimeUnavailable):
            failing.execute(user, session.id, "第一条", "req-1")
        assert repo.sessions[session.id].run_state == "idle"
        assert repo.sessions[session.id].active_run_id is None
        assert repo.list_messages(user.tenant_id, session.id) == []

        message, run_id = SendMessage(repo, FakeRuntime()).execute(
            user, session.id, "重发", "req-2"
        )
        assert run_id == "run-1"
        assert message.seq == 1
        assert [m.content for m in repo.list_messages(user.tenant_id, session.id)] == [
            [{"type": "text", "text": "重发"}]
        ]

    def test_session_title_and_message_content_respect_configured_limits(self) -> None:
        repo = InMemorySessions()
        user = self.make_user()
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

    def test_interrupted_session_rejects_new_message_until_resolved(self) -> None:
        repo = InMemorySessions()
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        RecordSessionStatus(repo).execute(user.tenant_id, session.id, "interrupted")
        with pytest.raises(SessionBusy):
            SendMessage(repo, FakeRuntime()).execute(user, session.id, "继续", "req-1")

    def test_stop_run_cancels_active_run_and_returns_to_idle_via_status(self) -> None:
        repo = InMemorySessions()
        runtime = FakeRuntime()
        user = self.make_user()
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

    def test_stop_run_requires_write_permission(self) -> None:
        repo = InMemorySessions()
        owner = self.make_user()
        viewer = self.make_user(role="viewer", tenant_id=owner.tenant_id)
        session = CreateSession(repo).execute(owner)
        with pytest.raises(SessionForbidden):
            StopRun(repo, FakeRuntime()).execute(viewer, session.id, "req-1")

    def test_cancelled_message_is_persisted_with_status_and_stream_cursor(self) -> None:
        repo = InMemorySessions()
        user = self.make_user()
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

    def test_record_session_status_rejects_unknown_state(self) -> None:
        repo = InMemorySessions()
        with pytest.raises(InvalidSessionInput):
            RecordSessionStatus(repo).execute(uuid4(), uuid4(), "bogus")

    def test_record_session_status_ignores_events_from_another_run(self) -> None:
        repo = InMemorySessions()
        runtime = FakeRuntime()
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        SendMessage(repo, runtime).execute(user, session.id, "开始", "req-1")

        rejected = RecordSessionStatus(repo).execute(
            user.tenant_id, session.id, "idle", run_id="run-0"
        )
        assert rejected is None
        assert repo.sessions[session.id].run_state == "running"
        assert repo.sessions[session.id].active_run_id == "run-1"

        RecordSessionStatus(repo).execute(user.tenant_id, session.id, "idle", run_id="run-1")
        assert repo.sessions[session.id].run_state == "idle"
        assert repo.sessions[session.id].active_run_id is None

    @pytest.mark.parametrize("paused_state", ["interrupted", "waiting"])
    def test_delayed_running_status_cannot_reopen_a_paused_turn(self, paused_state) -> None:
        repo = InMemorySessions()
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        repo.claim_run(user.tenant_id, session.id, NOW, run_id="run-paused")
        status = RecordSessionStatus(repo)
        paused = status.execute(user.tenant_id, session.id, paused_state, "run-paused")
        assert paused.run_state == paused_state

        assert status.execute(user.tenant_id, session.id, "running", "run-paused") is None
        assert repo.get(user.tenant_id, session.id) == paused

    def test_resume_marks_session_running_again(self) -> None:
        repo = InMemorySessions()
        runtime = FakeRuntime()
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        SendMessage(repo, runtime).execute(user, session.id, "开始", "req-1")
        RecordSessionStatus(repo).execute(user.tenant_id, session.id, "interrupted")

        run_id = ResumeInterrupt(repo, runtime).execute(
            user, session.id, "gate-1", InterruptAction.CONFIRM.value, None, "idem-1", "req-2"
        )
        assert run_id == "run-2"
        assert repo.sessions[session.id].run_state == "running"
        assert repo.sessions[session.id].active_run_id == "run-2"

    def test_append_message_failure_releases_run_lock(self) -> None:
        repo = InMemorySessions()
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        repo.fail_append = True
        with pytest.raises(RuntimeError):
            SendMessage(repo, FakeRuntime()).execute(user, session.id, "第一条", "req-1")
        assert repo.sessions[session.id].run_state == "idle"
        assert repo.sessions[session.id].active_run_id is None
        assert repo.sessions[session.id].run_claimed_at is None

        repo.fail_append = False
        message, run_id = SendMessage(repo, FakeRuntime()).execute(
            user, session.id, "重发", "req-2"
        )
        assert run_id == "run-1"
        assert message.seq == 1

    def test_stop_run_releases_session_when_runtime_lost_the_run(self) -> None:
        repo = InMemorySessions()
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        SendMessage(repo, FakeRuntime()).execute(user, session.id, "开始", "req-1")
        restarted = FakeRuntime(cancel_result=False)
        fresh, cancelled = StopRun(repo, restarted).execute(user, session.id, "req-early")
        assert not cancelled and fresh.active_run_id == "run-1"
        with pytest.raises(SessionBusy):
            SendMessage(repo, restarted).execute(user, session.id, "不能并发启动", "req-busy")
        repo.sessions[session.id] = replace(
            fresh, run_claimed_at=datetime.now(UTC) - timedelta(hours=1)
        )

        stopped, cancelled = StopRun(repo, restarted).execute(user, session.id, "req-stop")
        assert cancelled is False
        assert stopped.run_state == "cancelled"
        assert stopped.active_run_id is None
        assert repo.sessions[session.id].run_state == "cancelled"
        assert repo.sessions[session.id].run_claimed_at is None

        message, run_id = SendMessage(repo, FakeRuntime()).execute(
            user, session.id, "重发", "req-2"
        )
        assert run_id == "run-1"
        assert message.seq == 2

    def test_stop_run_cancels_interrupted_session(self) -> None:
        repo = InMemorySessions()
        runtime = FakeRuntime(cancel_result=False)
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        SendMessage(repo, FakeRuntime()).execute(user, session.id, "开始", "req-1")
        RecordSessionStatus(repo).execute(user.tenant_id, session.id, "interrupted")

        stopped, cancelled = StopRun(repo, runtime).execute(user, session.id, "req-stop")
        assert cancelled is False
        assert len(runtime.cancels) == 1
        assert stopped.run_state == "cancelled"
        assert repo.sessions[session.id].run_state == "cancelled"
        assert repo.sessions[session.id].active_run_id is None

    def test_stale_running_session_is_reclaimed_on_next_message(self) -> None:
        repo = InMemorySessions()
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        stale_at = datetime.now(UTC) - timedelta(hours=1)
        repo.claim_run(user.tenant_id, session.id, stale_at)
        repo.set_active_run(user.tenant_id, session.id, "run-dead", stale_at)

        message, run_id = SendMessage(repo, FakeRuntime()).execute(
            user, session.id, "重试", "req-2"
        )
        assert run_id == "run-1"
        assert message.seq == 1
        assert repo.sessions[session.id].run_state == "running"
        assert repo.sessions[session.id].active_run_id == "run-1"

    def test_runtime_status_event_refreshes_running_lease(self) -> None:
        repo = InMemorySessions()
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        SendMessage(repo, FakeRuntime()).execute(user, session.id, "开始", "req-1")
        stale_at = datetime.now(UTC) - timedelta(hours=1)
        repo.sessions[session.id] = replace(repo.sessions[session.id], run_claimed_at=stale_at)

        RecordSessionStatus(repo).execute(user.tenant_id, session.id, "running")
        assert repo.sessions[session.id].run_claimed_at > stale_at
        with pytest.raises(SessionBusy):
            SendMessage(repo, FakeRuntime()).execute(user, session.id, "再来", "req-2")

    def test_resume_claims_interrupted_session_before_calling_runtime(self) -> None:
        repo = InMemorySessions()
        runtime = FakeRuntime()
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        SendMessage(repo, runtime).execute(user, session.id, "开始", "req-1")
        RecordSessionStatus(repo).execute(user.tenant_id, session.id, "interrupted")
        observed: list[str] = []
        runtime.on_resume = lambda: observed.append(repo.sessions[session.id].run_state)

        run_id = ResumeInterrupt(repo, runtime).execute(
            user, session.id, "gate-1", InterruptAction.CONFIRM.value, None, "idem-1", "req-2"
        )
        assert run_id == "run-2"
        assert observed == ["running"]
        assert repo.sessions[session.id].run_state == "running"
        assert repo.sessions[session.id].active_run_id == "run-2"

    def test_resume_does_not_overwrite_session_that_finished_to_idle(self) -> None:
        repo = InMemorySessions()
        runtime = FakeRuntime()
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        SendMessage(repo, FakeRuntime()).execute(user, session.id, "开始", "req-1")
        RecordSessionStatus(repo).execute(user.tenant_id, session.id, "interrupted")
        runtime.on_resume = lambda: RecordSessionStatus(repo).execute(
            user.tenant_id, session.id, "idle"
        )

        run_id = ResumeInterrupt(repo, runtime).execute(
            user, session.id, "gate-1", InterruptAction.CONFIRM.value, None, "idem-1", "req-2"
        )
        assert run_id == "run-2"
        assert repo.sessions[session.id].run_state == "idle"
        assert repo.sessions[session.id].active_run_id is None

    def test_resume_cannot_claim_a_newer_interruption_after_reading_an_older_one(self) -> None:
        repo = InMemorySessions()
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        repo.claim_run(user.tenant_id, session.id, NOW, run_id="gate-run")
        observed = RecordSessionStatus(repo).execute(
            user.tenant_id, session.id, "interrupted", "gate-run"
        )
        newer = replace(observed, active_run_id="new-gate-run")
        repo.sessions[session.id] = newer
        runtime = FakeRuntime()

        with patch.object(repo, "get", return_value=observed), pytest.raises(InterruptNotPending):
            ResumeInterrupt(repo, runtime).execute(
                user, session.id, "gate-1", "confirm", None, "idem-stale", "req-stale"
            )
        assert runtime.resumes == []
        assert repo.get(user.tenant_id, session.id) == newer

    def test_resume_runtime_failure_restores_interrupted_state(self) -> None:
        repo = InMemorySessions()
        runtime = FakeRuntime(fail_resume=True)
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        SendMessage(repo, FakeRuntime()).execute(user, session.id, "开始", "req-1")
        RecordSessionStatus(repo).execute(user.tenant_id, session.id, "interrupted")

        with pytest.raises(RuntimeUnavailable):
            ResumeInterrupt(repo, runtime).execute(
                user, session.id, "gate-1", InterruptAction.CONFIRM.value, None, "idem-1", "req-2"
            )
        assert repo.sessions[session.id].run_state == "interrupted"

    def test_duplicate_resume_with_different_key_does_not_call_runtime_again(self) -> None:
        repo = InMemorySessions()
        runtime = FakeRuntime()
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        SendMessage(repo, runtime).execute(user, session.id, "开始", "req-1")
        RecordSessionStatus(repo).execute(user.tenant_id, session.id, "interrupted")
        first = ResumeInterrupt(repo, runtime).execute(
            user, session.id, "gate-1", InterruptAction.CONFIRM.value, None, "idem-1", "req-2"
        )
        assert first == "run-2"

        with pytest.raises(InterruptNotPending):
            ResumeInterrupt(repo, runtime).execute(
                user, session.id, "gate-1", InterruptAction.CONFIRM.value, None, "idem-2", "req-3"
            )
        assert len(runtime.resumes) == 1
        assert repo.sessions[session.id].run_state == "running"
        assert repo.sessions[session.id].active_run_id == "run-2"

    def test_resume_when_session_is_not_interrupted_does_not_call_runtime(self) -> None:
        repo = InMemorySessions()
        runtime = FakeRuntime()
        user = self.make_user()
        session = CreateSession(repo).execute(user)

        with pytest.raises(InterruptNotPending):
            ResumeInterrupt(repo, runtime).execute(
                user, session.id, "gate-1", InterruptAction.CONFIRM.value, None, "idem-1", "req-2"
            )
        assert runtime.resumes == []
        assert repo.sessions[session.id].run_state == "idle"

    def test_duplicate_resume_with_same_key_is_idempotent_after_success(self) -> None:
        repo = InMemorySessions()
        runtime = FakeRuntime()
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        SendMessage(repo, runtime).execute(user, session.id, "开始", "req-1")
        RecordSessionStatus(repo).execute(user.tenant_id, session.id, "interrupted")

        first = ResumeInterrupt(repo, runtime).execute(
            user, session.id, "gate-1", InterruptAction.CONFIRM.value, None, "idem-1", "req-2"
        )
        replay = ResumeInterrupt(repo, runtime).execute(
            user, session.id, "gate-1", InterruptAction.CONFIRM.value, None, "idem-1", "req-3"
        )
        assert first == replay == "run-2"
        assert len(runtime.resumes) == 1
        assert repo.sessions[session.id].run_state == "running"
        assert repo.sessions[session.id].active_run_id == "run-2"

        RecordSessionStatus(repo).execute(user.tenant_id, session.id, "idle", run_id=first)
        late_replay = ResumeInterrupt(repo, runtime).execute(
            user, session.id, "gate-1", InterruptAction.CONFIRM.value, None, "idem-1", "req-4"
        )
        assert late_replay == "run-2"
        assert len(runtime.resumes) == 1
        assert repo.sessions[session.id].run_state == "idle"

    def test_resume_claims_a_preallocated_run_id_before_calling_runtime(self) -> None:
        repo = InMemorySessions()
        runtime = FakeRuntime()
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        SendMessage(repo, runtime).execute(user, session.id, "开始", "req-1")
        RecordSessionStatus(repo).execute(user.tenant_id, session.id, "interrupted")
        observed: list[tuple[str, str | None, str | None]] = []

        def on_resume() -> None:
            request = runtime.resumes[-1]
            current = repo.sessions[session.id]
            observed.append((current.run_state, current.active_run_id, request.run_id))

        runtime.on_resume = on_resume
        ResumeInterrupt(repo, runtime).execute(
            user, session.id, "gate-1", InterruptAction.CONFIRM.value, None, "idem-1", "req-2"
        )
        assert observed == [("running", observed[0][2], observed[0][2])]
        assert observed[0][2]

    def test_send_message_claims_a_preallocated_run_id_before_calling_runtime(self) -> None:
        repo = InMemorySessions()
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        seen: list[tuple[str | None, str | None]] = []

        _, run_id = SendMessage(repo, ClaimObservingRuntime(repo, session.id, seen)).execute(
            user, session.id, "开始", "req-1"
        )
        assert seen and seen[0][0] == seen[0][1]
        assert seen[0][1] is not None
        assert run_id == "run-1"
        assert repo.sessions[session.id].active_run_id == "run-1"

    def test_claim_window_and_idle_ignore_redelivered_events_from_old_run(self) -> None:
        repo = InMemorySessions()
        runtime = FakeRuntime()
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        SendMessage(repo, runtime).execute(user, session.id, "开始", "req-1")
        assert repo.sessions[session.id].active_run_id == "run-1"
        RecordSessionStatus(repo).execute(user.tenant_id, session.id, "idle", run_id="run-1")
        assert repo.sessions[session.id].run_state == "idle"

        repo.claim_run(user.tenant_id, session.id, NOW)
        assert repo.sessions[session.id].run_state == "running"
        assert repo.sessions[session.id].active_run_id is None

        RecordSessionStatus(repo).execute(user.tenant_id, session.id, "idle", run_id="run-1")
        RecordSessionStatus(repo).execute(user.tenant_id, session.id, "running", run_id="run-1")
        RecordSessionStatus(repo).execute(user.tenant_id, session.id, "idle", run_id="run-0")
        assert repo.sessions[session.id].run_state == "running"
        assert repo.sessions[session.id].active_run_id is None

        repo.set_active_run(user.tenant_id, session.id, "run-2", NOW)
        RecordSessionStatus(repo).execute(user.tenant_id, session.id, "idle", run_id="run-1")
        assert repo.sessions[session.id].run_state == "running"
        assert repo.sessions[session.id].active_run_id == "run-2"

        RecordSessionStatus(repo).execute(user.tenant_id, session.id, "running", run_id="run-2")
        assert repo.sessions[session.id].run_state == "running"
        assert repo.sessions[session.id].active_run_id == "run-2"
        RecordSessionStatus(repo).execute(user.tenant_id, session.id, "idle", run_id="run-2")
        assert repo.sessions[session.id].run_state == "idle"
        assert repo.sessions[session.id].active_run_id is None

        RecordSessionStatus(repo).execute(user.tenant_id, session.id, "running", run_id="run-1")
        RecordSessionStatus(repo).execute(user.tenant_id, session.id, "idle", run_id="run-1")
        assert repo.sessions[session.id].run_state == "idle"
        assert repo.sessions[session.id].active_run_id is None

    def test_claim_run_can_record_the_preallocated_run_id_atomically(self) -> None:
        repo = InMemorySessions()
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        claimed = repo.claim_run(user.tenant_id, session.id, NOW, run_id="run-preallocated")
        assert claimed.run_state == "running"
        assert claimed.active_run_id == "run-preallocated"
        assert claimed.last_run_id == "run-preallocated"
        RecordSessionStatus(repo).execute(
            user.tenant_id, session.id, "idle", run_id="run-preallocated"
        )
        assert repo.sessions[session.id].run_state == "idle"
        assert repo.sessions[session.id].last_run_id == "run-preallocated"

    def test_initializing_legacy_session_does_not_adopt_a_late_run_status(self) -> None:

        repo = InMemorySessions()
        user = self.make_user()
        session = replace(CreateSession(repo).execute(user), kind="legacy_stage", stage="molecule")
        repo.sessions[session.id] = replace(session, status="initializing")
        with pytest.raises(HistoricalSessionReadOnly):
            RecordSessionStatus(repo).execute(user.tenant_id, session.id, "running", run_id="run-h")
        assert repo.sessions[session.id].status == "initializing"
        assert repo.sessions[session.id].run_state == "idle"
        assert repo.sessions[session.id].active_run_id is None

    def test_handoff_initialization_failure_after_idle_marks_session_failed(self) -> None:
        repo = InMemorySessions()
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        repo.sessions[session.id] = replace(
            session,
            status="initializing",
            handoff_id=uuid4(),
        )
        status = RecordSessionStatus(repo)
        status.execute(user.tenant_id, session.id, "running", run_id="run-init")
        assert repo.sessions[session.id].status == "active"
        assert repo.sessions[session.id].active_run_id == "run-init"
        status.execute(user.tenant_id, session.id, "idle", run_id="run-init")
        assert repo.sessions[session.id].run_state == "idle"
        assert repo.sessions[session.id].active_run_id is None

        # A failure attributed to another run does not own the session's last run.
        ignored = status.execute(
            user.tenant_id, session.id, "initializing_failed", run_id="run-other"
        )
        assert ignored is None
        assert repo.sessions[session.id].status == "active"

        failed = status.execute(
            user.tenant_id, session.id, "initializing_failed", run_id="run-init"
        )
        assert failed is not None
        assert failed.status == "initializing_failed"
        assert failed.run_state == "idle"
        assert repo.sessions[session.id].active_run_id is None

        # Redelivery of the same failure while it still owns the session stays idempotent.
        duplicate = status.execute(
            user.tenant_id, session.id, "initializing_failed", run_id="run-init"
        )
        assert duplicate is not None
        assert duplicate.status == "initializing_failed"

    def test_redelivered_handoff_failure_cannot_demote_a_retried_session(self) -> None:
        repo = InMemorySessions()
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        repo.sessions[session.id] = replace(
            session,
            status="initializing",
            handoff_id=uuid4(),
        )
        status = RecordSessionStatus(repo)
        status.execute(user.tenant_id, session.id, "running", run_id="run-init")
        status.execute(user.tenant_id, session.id, "idle", run_id="run-init")
        failed = status.execute(
            user.tenant_id, session.id, "initializing_failed", run_id="run-init"
        )
        assert failed is not None
        assert failed.status == "initializing_failed"

        reopened = repo.reopen_handoff_initialization(user.tenant_id, session.id, NOW)
        assert reopened is not None
        assert reopened.status == "initializing"
        assert reopened.last_run_id is None

        # Crash-redelivery while the retry is still queued must leave it initializing.
        assert (
            status.execute(
                user.tenant_id, session.id, "initializing_failed", run_id="run-init"
            )
            is None
        )
        assert repo.sessions[session.id].status == "initializing"

        # The retry run starts; the old failure must not demote it.
        status.execute(user.tenant_id, session.id, "running", run_id="run-retry")
        assert repo.sessions[session.id].active_run_id == "run-retry"
        assert (
            status.execute(
                user.tenant_id, session.id, "initializing_failed", run_id="run-init"
            )
            is None
        )
        current = repo.sessions[session.id]
        assert current.status == "active"
        assert current.run_state == "running"

        # The retry completes; redelivery must leave the active session untouched.
        status.execute(user.tenant_id, session.id, "idle", run_id="run-retry")
        assert (
            status.execute(
                user.tenant_id, session.id, "initializing_failed", run_id="run-init"
            )
            is None
        )
        current = repo.sessions[session.id]
        assert current.status == "active"
        assert current.run_state == "idle"
        assert current.active_run_id is None
        assert current.last_run_id == "run-retry"

    def test_handoff_initialization_failure_cannot_overwrite_a_running_turn(self) -> None:
        repo = InMemorySessions()
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        repo.sessions[session.id] = replace(
            session,
            status="initializing",
            handoff_id=uuid4(),
        )
        status = RecordSessionStatus(repo)
        status.execute(user.tenant_id, session.id, "running", run_id="run-init")

        assert (
            status.execute(
                user.tenant_id, session.id, "initializing_failed", run_id="run-old"
            )
            is None
        )
        current = repo.sessions[session.id]
        assert current.status == "active"
        assert current.run_state == "running"
        assert current.active_run_id == "run-init"

    def test_stop_run_false_race_does_not_cancel_newer_run(self) -> None:
        repo = InMemorySessions()
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        SendMessage(repo, FakeRuntime()).execute(user, session.id, "开始", "req-1")

        runtime = RacingStopRuntime(repo, session.id)
        current, cancelled = StopRun(repo, runtime).execute(user, session.id, "req-stop")
        assert cancelled is False
        assert current.run_state == "running"
        assert current.active_run_id == "run-new"
        assert repo.sessions[session.id].run_state == "running"
        assert repo.sessions[session.id].active_run_id == "run-new"

    def test_runtime_start_failure_release_does_not_clobber_newer_run(self) -> None:
        repo = InMemorySessions()
        user = self.make_user()
        session = CreateSession(repo).execute(user)

        with pytest.raises(RuntimeUnavailable):
            SendMessage(repo, RacingFailRuntime(repo, session.id)).execute(
                user, session.id, "开始", "req-1"
            )
        assert repo.sessions[session.id].run_state == "running"
        assert repo.sessions[session.id].active_run_id == "run-new"

    def test_resume_failure_restore_does_not_overwrite_newer_run(self) -> None:
        repo = InMemorySessions()
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        SendMessage(repo, FakeRuntime()).execute(user, session.id, "开始", "req-1")
        RecordSessionStatus(repo).execute(user.tenant_id, session.id, "interrupted")
        runtime = FakeRuntime(fail_resume=True)

        def replace_with_newer() -> None:
            repo.sessions[session.id] = replace(
                repo.sessions[session.id],
                run_state="running",
                active_run_id="run-newer",
                run_claimed_at=NOW,
            )

        runtime.on_resume = replace_with_newer
        with pytest.raises(RuntimeUnavailable):
            ResumeInterrupt(repo, runtime).execute(
                user, session.id, "gate-1", InterruptAction.CONFIRM.value, None, "idem-1", "req-2"
            )
        assert repo.sessions[session.id].run_state == "running"
        assert repo.sessions[session.id].active_run_id == "run-newer"

    def test_send_message_cancels_accepted_runtime_run_when_claim_was_lost(self) -> None:
        repo = InMemorySessions()
        user = self.make_user()
        session = CreateSession(repo).execute(user)

        runtime = LostClaimRuntime(repo, session.id)
        with pytest.raises(SessionBusy):
            SendMessage(repo, runtime).execute(user, session.id, "开始", "req-1")
        assert repo.sessions[session.id].run_state == "cancelled"
        assert [cancel.run_id for cancel in runtime.cancels] == ["run-1"]
