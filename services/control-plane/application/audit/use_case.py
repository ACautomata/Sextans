from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid5

from sextans.common import Uuid7

from application.admin_identity.model import AdminAccount
from application.audit.model import (
    AuditAction,
    AuditContext,
    AuditEntry,
    AuditForbidden,
    AuditOutcome,
    AuditQuery,
)
from application.audit.redaction import AuditRedactionPolicy, AuditRedactor
from application.audit.repository import AuditRepository


class AuditRecorder:
    """Append-only audit writer shared by all control-plane modules."""

    def __init__(
        self,
        repository: AuditRepository,
        redactor: AuditRedactionPolicy | None = None,
        context: AuditContext | None = None,
    ) -> None:
        self._repository = repository
        self._redactor = redactor or AuditRedactor
        self._context = context

    def with_context(self, context: AuditContext | None) -> AuditRecorder:
        return AuditRecorder(self._repository, self._redactor, context)

    def build_entry(
        self,
        *,
        tenant_id: UUID,
        actor_id: UUID | None,
        action: str | AuditAction,
        outcome: str | AuditOutcome = AuditOutcome.SUCCESS,
        resource_type: str | None = None,
        resource_id: UUID | None = None,
        detail: dict[str, Any] | None = None,
        context: AuditContext | None = None,
        now: datetime | None = None,
        event_id: str | None = None,
    ) -> AuditEntry:
        ctx = context or self._context
        # The event's UUID namespace keeps actions distinct even for opaque string IDs.
        entry_id = (
            Uuid7.new() if event_id is None else uuid5(uuid5(tenant_id, event_id), action)
        )
        return AuditEntry(
            id=entry_id,
            tenant_id=tenant_id,
            actor_id=actor_id,
            action=action.value if isinstance(action, AuditAction) else str(action),
            outcome=outcome.value if isinstance(outcome, AuditOutcome) else str(outcome),
            resource_type=resource_type,
            resource_id=resource_id,
            request_id=ctx.request_id if ctx else None,
            ip=ctx.ip if ctx else None,
            user_agent=ctx.user_agent if ctx else None,
            detail=self._redactor.redact_detail(detail),
            created_at=now or datetime.now(UTC),
        )

    def append(self, entry: AuditEntry) -> None:
        self._repository.append(entry)

    def record(
        self,
        *,
        tenant_id: UUID,
        actor_id: UUID | None,
        action: str | AuditAction,
        outcome: str | AuditOutcome = AuditOutcome.SUCCESS,
        resource_type: str | None = None,
        resource_id: UUID | None = None,
        detail: dict[str, Any] | None = None,
        context: AuditContext | None = None,
        now: datetime | None = None,
        event_id: str | None = None,
    ) -> AuditEntry:
        entry = self.build_entry(
            tenant_id=tenant_id,
            actor_id=actor_id,
            action=action,
            outcome=outcome,
            resource_type=resource_type,
            resource_id=resource_id,
            detail=detail,
            context=context,
            now=now,
            event_id=event_id,
        )
        self.append(entry)
        return entry


class ListAuditLogs:
    """Administrator-session audit inspection for the management portal."""

    def __init__(self, repository: AuditRepository) -> None:
        self._repository = repository

    def execute(self, admin: AdminAccount, query: AuditQuery | None = None) -> list[AuditEntry]:
        if not admin.is_active:
            raise AuditForbidden("active administrator required")
        effective = query or AuditQuery()
        limit = max(1, min(effective.limit, 200))
        offset = max(0, effective.offset)
        return self._repository.list_all(
            action=effective.action,
            resource_type=effective.resource_type,
            resource_id=effective.resource_id,
            outcome=effective.outcome,
            created_from=effective.created_from,
            created_to=effective.created_to,
            limit=limit,
            offset=offset,
        )


class PurgeAuditLogs:
    """Delete audit entries older than the retention window through the controlled purge path."""

    def __init__(self, repository: AuditRepository) -> None:
        self._repository = repository

    def execute(self, retention_days: int, now: datetime | None = None) -> int:
        if retention_days <= 0:
            raise ValueError("retention_days must be positive")
        cutoff = (now or datetime.now(UTC)) - timedelta(days=retention_days)
        return self._repository.purge_before(cutoff)
