from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime
from typing import Protocol
from uuid import UUID

from sextans_contracts import RuntimeRunRequest, SSEEvent

from application.session.model import Message, Session


class SessionRepository(Protocol):
    def add(self, session: Session) -> None: ...

    def get(self, tenant_id: UUID, session_id: UUID) -> Session | None: ...

    def list_for_user(
        self, tenant_id: UUID, user_id: UUID, include_all: bool
    ) -> list[Session]: ...

    def archive(self, tenant_id: UUID, session_id: UUID, now: datetime) -> Session: ...

    def append_message(
        self,
        *,
        tenant_id: UUID,
        session_id: UUID,
        role: str,
        content: list[dict],
        now: datetime,
        event_id: str | None = None,
    ) -> Message: ...

    def list_messages(self, tenant_id: UUID, session_id: UUID) -> list[Message]: ...


class AgentRuntimeGateway(Protocol):
    def start_run(self, request: RuntimeRunRequest) -> str: ...


class EventStreamReader(Protocol):
    def read_after(
        self, session_id: UUID, after_id: str, block_ms: int
    ) -> AsyncIterator[tuple[str, SSEEvent] | None]: ...
