from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from application.identity.model import (
    InvalidCredentials,
    Tenant,
    User,
)
from application.identity.use_case import AuthenticateUser
from application.session.access import SessionAccessGuard
from application.session.model import (
    InvalidSessionInput,
    Message,
    Session,
    SessionBusy,
    SessionForbidden,
    SessionNotFound,
    SessionNotWritable,
)
from application.session.use_case import (
    CreateSession,
    GetSession,
    ListMessages,
    ListSessions,
    RecordAssistantMessage,
    SendMessage,
)
from sextans.contracts import RuntimeRunRequest

NOW = datetime(2026, 1, 1, tzinfo=UTC)


class InMemoryUsers:
    def __init__(self, user: User, tenant: Tenant) -> None:
        self.user = user
        self.tenant = tenant

    def find_by_username(self, username: str) -> User | None:
        return self.user if self.user.username == username else None

    def find_by_id(self, user_id: UUID) -> User | None:
        return self.user if self.user.id == user_id else None

    def find_tenant(self, tenant_id: UUID) -> Tenant | None:
        return self.tenant if self.tenant.id == tenant_id else None

    def record_login_failure(self, user_id: UUID, now: datetime) -> User:
        if self.user.id == user_id:
            self.user = self.user.record_login_failure(now)
        return self.user

    def save_login_success(self, user: User, now: datetime) -> User | None:
        if self.user.is_locked(now):
            return None
        self.user = self.user.record_login_success(now)
        return self.user


class PlainHasher:
    def verify(self, raw_password: str, encoded: str) -> bool:
        return raw_password == encoded


class RecordingHasher:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def verify(self, raw_password: str, encoded: str) -> bool:
        self.calls.append((raw_password, encoded))
        return raw_password == encoded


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
            **{
                **session.__dict__,
                "active_run_id": run_id,
                "run_claimed_at": now,
                "updated_at": now,
            }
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
            **{
                **session.__dict__,
                "run_state": "idle",
                "active_run_id": None,
                "run_claimed_at": None,
                "updated_at": now,
            }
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
            session = self.sessions[session_id]
            self.sessions[session_id] = Session(**{**session.__dict__, "last_event_id": stream_id})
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
    def __init__(self) -> None:
        self.requests: list[RuntimeRunRequest] = []

    def start_run(self, request: RuntimeRunRequest) -> str:
        self.requests.append(request)
        return "run-1"


class LockingHasher:
    """Locks the account in the repository while a correct password is verified."""

    def __init__(self, repo: InMemoryUsers, now: datetime) -> None:
        self._repo = repo
        self._now = now

    def verify(self, raw_password: str, encoded: str) -> bool:
        for _ in range(5):
            self._repo.record_login_failure(self._repo.user.id, self._now)
        return raw_password == encoded


class RecordingAudit:
    def __init__(self) -> None:
        self.entries: list[dict] = []

    def record(self, **kwargs) -> dict:
        self.entries.append(kwargs)
        return kwargs


class TestUseCases:
    def make_user(self, role: str = "member", tenant_id: UUID | None = None) -> User:
        return User(
            id=uuid4(),
            tenant_id=tenant_id or uuid4(),
            username="demo",
            role=role,
            password_hash="hash",
        )

    def test_login_success_and_lockout(self) -> None:
        user = self.make_user()
        tenant = Tenant(id=user.tenant_id, name="demo", slug="demo")
        repo = InMemoryUsers(user, tenant)
        use_case = AuthenticateUser(repo, PlainHasher())

        logged_in = use_case.execute("demo", "hash", NOW)
        assert logged_in.last_login_at == NOW

        for _ in range(5):
            with pytest.raises(InvalidCredentials) as failure:
                use_case.execute("demo", "wrong", NOW)
            assert str(failure.value) == "invalid username or password"
        with pytest.raises(InvalidCredentials) as locked:
            use_case.execute("demo", "hash", NOW)
        assert str(locked.value) == "invalid username or password"
        assert repo.user.locked_until == NOW + timedelta(minutes=15)

    def test_correct_password_cannot_unlock_account_locked_during_verification(self) -> None:
        user = self.make_user()
        tenant = Tenant(id=user.tenant_id, name="demo", slug="demo")
        repo = InMemoryUsers(user, tenant)
        use_case = AuthenticateUser(repo, LockingHasher(repo, NOW))

        with pytest.raises(InvalidCredentials) as failure:
            use_case.execute("demo", "hash", NOW)

        assert str(failure.value) == "invalid username or password"
        assert repo.user.failed_login_count == 5
        assert repo.user.locked_until == NOW + timedelta(minutes=15)
        assert repo.user.last_login_at is None

    def test_all_login_failure_modes_share_one_error(self) -> None:
        user = self.make_user()
        tenant = Tenant(id=user.tenant_id, name="demo", slug="demo")
        locked_at = NOW + timedelta(minutes=15)
        scenarios = [
            (user, tenant, "ghost", "hash"),
            (user, tenant, "demo", "wrong"),
            (replace(user, is_active=False), tenant, "demo", "hash"),
            (user, replace(tenant, status="suspended"), "demo", "hash"),
            (replace(user, locked_until=locked_at), tenant, "demo", "hash"),
        ]
        messages = set()
        for scenario_user, scenario_tenant, username, password in scenarios:
            repo = InMemoryUsers(scenario_user, scenario_tenant)
            use_case = AuthenticateUser(repo, PlainHasher())
            with pytest.raises(InvalidCredentials) as failure:
                use_case.execute(username, password, NOW)
            messages.add(str(failure.value))
        assert messages == {"invalid username or password"}

    def test_unknown_username_still_verifies_a_password_hash(self) -> None:
        user = self.make_user()
        tenant = Tenant(id=user.tenant_id, name="demo", slug="demo")
        hasher = RecordingHasher()
        use_case = AuthenticateUser(InMemoryUsers(user, tenant), hasher)

        with pytest.raises(InvalidCredentials):
            use_case.execute("ghost", "secret", NOW)

        assert len(hasher.calls) == 1
        assert hasher.calls[0][0] == "secret"
        assert hasher.calls[0][1]

    def test_create_session_requires_writable_role(self) -> None:
        repo = InMemorySessions()
        viewer = self.make_user(role="viewer")
        with pytest.raises(SessionForbidden):
            CreateSession(repo).execute(viewer)
        member = self.make_user(role="member")
        session = CreateSession(repo).execute(member, title=" ")
        assert session.title == "新会话"
        assert session.status == "active"
        with pytest.raises(InvalidSessionInput):
            CreateSession(repo).execute(member, stage="unknown")

    def test_user_title_is_rejected_over_limit_while_derived_handoff_title_is_truncated(
        self,
    ) -> None:
        user = self.make_user()
        with pytest.raises(InvalidSessionInput):
            Session.create(
                tenant_id=user.tenant_id,
                user_id=user.id,
                stage="molecule",
                title="x" * 11,
                now=NOW,
                max_title_length=10,
            )
        parent = Session(
            id=uuid4(),
            tenant_id=user.tenant_id,
            user_id=user.id,
            stage="molecule",
            title="x" * 8,
            status="active",
            depth=0,
            created_at=NOW,
            updated_at=NOW,
        )
        derived_title = "x" * 8 + " · 配方设计"
        downstream = Session.create_downstream(
            parent=parent,
            handoff_id=uuid4(),
            stage="formulation",
            title=derived_title,
            now=NOW,
            max_title_length=10,
        )
        assert downstream.title == derived_title[:10]
        assert len(downstream.title) == 10

        full_parent = Session(
            id=uuid4(),
            tenant_id=user.tenant_id,
            user_id=user.id,
            stage="molecule",
            title="x" * 200,
            status="active",
            depth=0,
            created_at=NOW,
            updated_at=NOW,
        )
        full_downstream = Session.create_downstream(
            parent=full_parent,
            handoff_id=uuid4(),
            stage="formulation",
            title="x" * 200 + " · 配方设计",
            now=NOW,
        )
        assert len(full_downstream.title) == 200

    def test_tenant_isolation_hides_sessions(self) -> None:
        repo = InMemorySessions()
        owner = self.make_user()
        other_tenant_user = self.make_user(tenant_id=uuid4())
        session = CreateSession(repo).execute(owner)
        with pytest.raises(SessionNotFound):
            GetSession(repo).execute(other_tenant_user, session.id)
        assert ListSessions(repo).execute(other_tenant_user) == []

    def test_admin_sees_all_sessions_in_tenant_only(self) -> None:
        repo = InMemorySessions()
        owner = self.make_user()
        admin = self.make_user(role="admin", tenant_id=owner.tenant_id)
        other_admin = self.make_user(role="admin")
        session = CreateSession(repo).execute(owner)
        assert [s.id for s in ListSessions(repo).execute(admin)] == [session.id]
        assert ListSessions(repo).execute(other_admin) == []

    def test_send_message_persists_then_calls_runtime_with_incrementing_seq(self) -> None:
        repo = InMemorySessions()
        runtime = FakeRuntime()
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        use_case = SendMessage(repo, runtime)

        first, run_id = use_case.execute(user, session.id, "第一条", "req-1")
        repo.release_run(user.tenant_id, session.id, NOW, run_id=run_id)
        second, _ = use_case.execute(
            user, session.id, [{"type": "text", "text": "第二条"}], "req-2"
        )

        assert first.seq == 1
        assert second.seq == 2
        assert run_id == "run-1"
        assert runtime.requests[0].message.id == first.id
        assert runtime.requests[0].tenant_id == user.tenant_id
        assert [m.seq for m in ListMessages(repo).execute(user, session.id)] == [1, 2]

    def test_send_message_rejects_empty_content(self) -> None:
        repo = InMemorySessions()
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        with pytest.raises(InvalidSessionInput):
            SendMessage(repo, FakeRuntime()).execute(user, session.id, "   ", "req-1")

    def test_archived_session_rejects_messages(self) -> None:
        repo = InMemorySessions()
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        repo.sessions[session.id] = Session(**{**session.__dict__, "status": "archived"})
        with pytest.raises(SessionNotWritable):
            SendMessage(repo, FakeRuntime()).execute(user, session.id, "hi", "req-1")

    def test_record_assistant_message_appends_next_seq(self) -> None:
        repo = InMemorySessions()
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        SendMessage(repo, FakeRuntime()).execute(user, session.id, "hi", "req-1")
        assistant = RecordAssistantMessage(repo).execute(
            user.tenant_id, session.id, [{"type": "text", "text": "回复"}], "event-1"
        )
        assert assistant.seq == 2
        assert assistant.role == "assistant"

    def test_record_assistant_message_is_idempotent_by_event_id(self) -> None:
        repo = InMemorySessions()
        user = self.make_user()
        session = CreateSession(repo).execute(user)
        SendMessage(repo, FakeRuntime()).execute(user, session.id, "hi", "req-1")
        use_case = RecordAssistantMessage(repo)

        content = [{"type": "text", "text": "回复"}]
        first = use_case.execute(user.tenant_id, session.id, content, "evt-1")
        second = use_case.execute(user.tenant_id, session.id, content, "evt-1")

        assert second.id == first.id
        assert second.seq == first.seq
        assert len(ListMessages(repo).execute(user, session.id)) == 2

    def test_session_access_guard_loads_owned_sessions_and_audits_foreign_access(self) -> None:

        sessions = InMemorySessions()
        owner = self.make_user("member")
        other = self.make_user("member", tenant_id=owner.tenant_id)
        session = Session.create(
            tenant_id=owner.tenant_id,
            user_id=owner.id,
            title="mine",
            now=NOW,
        )
        sessions.add(session)
        audit = RecordingAudit()
        guard = SessionAccessGuard(sessions, audit)

        assert guard.load(owner, session.id).id == session.id
        assert audit.entries == []

        with pytest.raises(SessionNotFound):
            guard.load(owner, uuid4())

        with pytest.raises(SessionForbidden):
            guard.load(other, session.id)
        assert audit.entries[-1]["action"] == "permission.denied"
        assert audit.entries[-1]["outcome"] == "denied"
        assert audit.entries[-1]["resource_type"] == "session"
        assert audit.entries[-1]["resource_id"] == session.id
        assert audit.entries[-1]["detail"] == {
            "reason": "not_session_owner",
            "role": "member",
        }

    def test_session_access_guard_requires_write_role_and_records_resource_override(self) -> None:

        sessions = InMemorySessions()
        owner = self.make_user("member")
        viewer = self.make_user("viewer", tenant_id=owner.tenant_id)
        session = Session.create(
            tenant_id=owner.tenant_id,
            user_id=owner.id,
            title="mine",
            now=NOW,
        )
        sessions.add(session)
        audit = RecordingAudit()
        guard = SessionAccessGuard(sessions, audit)

        guard.require_write(owner, session)
        assert audit.entries == []

        artifact_id = uuid4()
        with pytest.raises(SessionForbidden):
            guard.require_write(viewer, session, resource_type="artifact", resource_id=artifact_id)
        assert audit.entries[-1]["resource_type"] == "artifact"
        assert audit.entries[-1]["resource_id"] == artifact_id
        assert audit.entries[-1]["detail"] == {"reason": "read_only_role", "role": "viewer"}

    def test_session_access_guard_without_audit_sink_still_enforces_permissions(self) -> None:

        sessions = InMemorySessions()
        owner = self.make_user("member")
        viewer = self.make_user("viewer", tenant_id=owner.tenant_id)
        session = Session.create(
            tenant_id=owner.tenant_id,
            user_id=owner.id,
            title="mine",
            now=NOW,
        )
        sessions.add(session)
        guard = SessionAccessGuard(sessions)
        with pytest.raises(SessionForbidden):
            guard.require_write(viewer, session)
        with pytest.raises(SessionForbidden):
            guard.load(self.make_user("member", tenant_id=owner.tenant_id), session.id)

    def test_create_session_denial_is_recorded_through_access_guard(self) -> None:
        sessions = InMemorySessions()
        viewer = self.make_user("viewer")
        audit = RecordingAudit()
        with pytest.raises(SessionForbidden):
            CreateSession(sessions, audit=audit).execute(viewer)
        assert audit.entries[-1]["action"] == "permission.denied"
        assert audit.entries[-1]["resource_id"] is None
        assert audit.entries[-1]["detail"] == {
            "reason": "role_cannot_create_sessions",
            "role": "viewer",
        }

    def test_viewer_sees_and_reads_all_sessions_in_tenant_only(self) -> None:
        repo = InMemorySessions()
        owner = self.make_user("member")
        viewer = self.make_user("viewer", tenant_id=owner.tenant_id)
        other_viewer = self.make_user("viewer")
        session = CreateSession(repo).execute(owner)
        assert [s.id for s in ListSessions(repo).execute(viewer)] == [session.id]
        assert GetSession(repo).execute(viewer, session.id).id == session.id
        assert ListSessions(repo).execute(other_viewer) == []
        with pytest.raises(SessionNotFound):
            GetSession(repo).execute(other_viewer, session.id)

    def test_admin_can_write_only_own_sessions(self) -> None:

        repo = InMemorySessions()
        owner = self.make_user("member")
        admin = self.make_user("admin", tenant_id=owner.tenant_id)
        owner_session = CreateSession(repo).execute(owner)
        admin_session = CreateSession(repo).execute(admin)
        audit = RecordingAudit()
        guard = SessionAccessGuard(repo, audit)

        assert {s.id for s in ListSessions(repo).execute(admin)} == {
            owner_session.id,
            admin_session.id,
        }
        assert GetSession(repo).execute(admin, owner_session.id).id == owner_session.id
        with pytest.raises(SessionForbidden):
            SendMessage(repo, FakeRuntime()).execute(admin, owner_session.id, "越权", "req-1")
        with pytest.raises(SessionForbidden):
            guard.require_write(admin, owner_session)
        assert audit.entries[-1]["detail"] == {"reason": "not_session_owner", "role": "admin"}

        guard.require_write(admin, admin_session)
        message, _ = SendMessage(repo, FakeRuntime()).execute(
            admin, admin_session.id, "自己的会话", "req-2"
        )
        assert message.seq == 1
