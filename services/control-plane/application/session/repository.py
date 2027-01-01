from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import datetime
from typing import Protocol
from uuid import UUID

from sextans.contracts import (
    ManualCompactRequest,
    ManualCompactResponse,
    RuntimeCancelRequest,
    RuntimeResumeRequest,
    RuntimeRunRequest,
    SSEEvent,
)

from application.session.model import Message, ResumeRecord, Session, ToolCall


class SessionRepository(Protocol):
    """Conditional run writes return None on conflicts. A null owner is never a wildcard."""

    def add(self, session: Session) -> None: ...

    def get(self, tenant_id: UUID, session_id: UUID) -> Session | None: ...

    def list_for_user(
        self, tenant_id: UUID, user_id: UUID, include_all: bool
    ) -> list[Session]: ...

    def lineage_for_user(
        self, tenant_id: UUID, user_id: UUID, include_all: bool
    ) -> list[Session]: ...

    def set_status(
        self, tenant_id: UUID, session_id: UUID, status: str, now: datetime
    ) -> Session | None: ...

    def archive(self, tenant_id: UUID, session_id: UUID, now: datetime) -> Session: ...

    def reopen_handoff_initialization(
        self, tenant_id: UUID, session_id: UUID, now: datetime
    ) -> Session | None: ...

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
    ) -> Session: ...

    def set_active_run(
        self,
        tenant_id: UUID,
        session_id: UUID,
        run_id: str,
        now: datetime,
        *,
        expected_active_run_id: str | None = None,
    ) -> Session | None: ...

    def release_run(
        self,
        tenant_id: UUID,
        session_id: UUID,
        now: datetime,
        *,
        run_id: str | None,
    ) -> Session | None: ...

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
    ) -> Session | None: ...

    def restore_interrupted(
        self,
        tenant_id: UUID,
        session_id: UUID,
        active_run_id: str | None,
        now: datetime,
        *,
        expected_run_id: str | None,
    ) -> Session | None: ...

    def find_resume(
        self, tenant_id: UUID, session_id: UUID, idempotency_key: str
    ) -> ResumeRecord | None: ...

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
    ) -> None: ...

    def append_message(
        self,
        *,
        tenant_id: UUID,
        session_id: UUID,
        role: str,
        content: list[dict],
        now: datetime,
        event_id: str | None = None,
        status: str = "completed",
        stream_id: str | None = None,
        skill_activations: list[dict] | None = None,
    ) -> Message: ...

    def list_messages(self, tenant_id: UUID, session_id: UUID) -> list[Message]: ...

    def delete_message(self, tenant_id: UUID, session_id: UUID, message_id: UUID) -> None: ...

    def set_review_mode(
        self, tenant_id: UUID, session_id: UUID, mode: str, now: datetime
    ) -> Session: ...

    def record_tool_call_review(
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
    ) -> ToolCall: ...

    def record_tool_call_started(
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
    ) -> ToolCall: ...

    def record_tool_call_completed(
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
    ) -> ToolCall: ...


class AgentRuntimeGateway(Protocol):
    def start_run(self, request: RuntimeRunRequest) -> str: ...

    def resume(self, request: RuntimeResumeRequest, idempotency_key: str) -> str: ...

    def cancel(self, request: RuntimeCancelRequest) -> bool: ...


class ContextCompactionGateway(Protocol):
    def compact(self, request: ManualCompactRequest) -> ManualCompactResponse: ...


class EventStreamReader(Protocol):
    def read_after(
        self, session_id: UUID, after_id: str, block_ms: int
    ) -> AsyncGenerator[tuple[str, SSEEvent] | None, None]: ...
