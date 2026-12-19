from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Protocol
from uuid import UUID


@dataclass(frozen=True)
class AuditEntry:
    tenant_id: UUID
    action: str
    resource_type: str
    resource_id: str
    outcome: str
    actor_id: UUID | None = None
    request_id: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)


class AuditRecorder(Protocol):
    def record(self, entry: AuditEntry) -> None: ...


class LoggingAuditRecorder:
    """Minimal audit sink until the canonical AuditLog adapter is merged (ticket #23)."""

    def __init__(self) -> None:
        self._logger = logging.getLogger("sextans.audit")

    def record(self, entry: AuditEntry) -> None:
        self._logger.info(
            "audit action=%s resource_type=%s resource_id=%s outcome=%s detail=%s",
            entry.action,
            entry.resource_type,
            entry.resource_id,
            entry.outcome,
            entry.detail,
        )
