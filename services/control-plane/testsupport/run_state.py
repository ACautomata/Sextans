from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from uuid import UUID

from application.session.model import Session


class InMemoryRunState:
    """Conditional session writes shared by the in-memory session repositories."""

    def __init__(self, sessions: dict[UUID, Session]) -> None:
        self.sessions = sessions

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
        failure: str | None = None,
    ) -> Session | None:
        session = self.sessions.get(session_id)
        if session is None or session.tenant_id != tenant_id or session.kind != "research_task":
            return None
        if activate and session.status != "initializing":
            return None
        if (
            session.active_run_id != expected_active_run_id
            or session.run_state not in expected_states
        ):
            return None
        if (
            expected_claimed_at is not None or expected_updated_at is not None
        ) and session.run_claimed_at != expected_claimed_at:
            return None
        if expected_updated_at is not None and session.updated_at != expected_updated_at:
            return None
        terminal = run_state in {"idle", "cancelled", "archive_failed"}
        active = None if terminal else session.active_run_id
        if run_state in {"running", "waiting"} and run_id is not None:
            active = run_id
        updated = replace(
            session,
            run_state=run_state,
            status="active" if activate else session.status,
            active_run_id=active,
            last_run_id=run_id if run_id is not None else session.last_run_id,
            run_claimed_at=max(session.run_claimed_at or now, now)
            if run_state == "running"
            else None,
            waiting_for=[] if terminal or run_state == "interrupted" else session.waiting_for,
            updated_at=max(session.updated_at, now),
        )
        self.sessions[session_id] = updated
        return updated
