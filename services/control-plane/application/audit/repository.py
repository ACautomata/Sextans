from __future__ import annotations

from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from application.audit.model import AuditContext, AuditEntry


class AuditRepository(Protocol):
    def append(self, entry: AuditEntry) -> None: ...

    def list_for_tenant(
        self,
        tenant_id: UUID,
        *,
        action: str | None = None,
        resource_type: str | None = None,
        resource_id: UUID | None = None,
        outcome: str | None = None,
        created_from: datetime | None = None,
        created_to: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[AuditEntry]: ...

    def list_all(
        self,
        *,
        action: str | None = None,
        resource_type: str | None = None,
        resource_id: UUID | None = None,
        outcome: str | None = None,
        created_from: datetime | None = None,
        created_to: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[AuditEntry]: ...

    def purge_before(self, cutoff: datetime) -> int: ...


class AuditSink(Protocol):
    def record(
        self,
        *,
        tenant_id: UUID,
        actor_id: UUID | None,
        action: str,
        outcome: str = "success",
        resource_type: str | None = None,
        resource_id: UUID | None = None,
        detail: dict[str, Any] | None = None,
        context: AuditContext | None = None,
        now: datetime | None = None,
        event_id: str | None = None,
    ) -> AuditEntry: ...
