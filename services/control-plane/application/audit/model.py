from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from sextans.common import Uuid7

AUDIT_OUTCOMES = ("success", "denied", "error")
UNKNOWN_TENANT_ID = UUID(int=0)


class AuditError(Exception):
    pass


class AuditForbidden(AuditError):
    pass


class AuditOutcome(StrEnum):
    SUCCESS = "success"
    DENIED = "denied"
    ERROR = "error"


class AuditAction(StrEnum):
    LOGIN = "auth.login"
    LOGIN_FAILED = "auth.login_failed"
    LOGOUT = "auth.logout"
    SESSION_CREATED = "session.created"
    SESSION_ARCHIVED = "session.archived"
    MESSAGE_SENT = "message.sent"
    RUN_STOPPED = "run.stopped"
    RUN_FAILED = "run.failed"
    REVIEW_DECIDED = "review.decided"
    REVIEW_INTERRUPT_REQUESTED = "review.interrupt_requested"
    REVIEW_INTERRUPT_RESOLVED = "review.interrupt_resolved"
    TOOL_CALL_REVIEWED = "tool_call.reviewed"
    TOOL_CALL_COMPLETED = "tool_call.completed"
    ARTIFACT_CREATED = "artifact.created"
    ARTIFACT_CONFIRMED = "artifact.confirmed"
    ARTIFACT_EDITED = "artifact.edited"
    ARTIFACT_REJECTED = "artifact.rejected"
    ARTIFACT_EXPORTED = "artifact.exported"
    ARTIFACT_DOWNLOADED = "artifact.downloaded"
    SKILL_ACTIVATED = "skill.activated"
    SKILL_DEACTIVATED = "skill.deactivated"
    PERMISSION_DENIED = "permission.denied"
    ADMIN_AUDIT_VIEWED = "admin.audit_viewed"
    DOCUMENT_INGESTED = "admin.document_ingested"
    DOCUMENT_RETRIED = "admin.document_retried"
    DOCUMENT_UNPUBLISHED = "admin.document_unpublished"


@dataclass(frozen=True)
class AuditContext:
    """Request-scoped metadata attached to every audit entry."""

    request_id: str | None = None
    ip: str | None = None
    user_agent: str | None = None


@dataclass(frozen=True)
class AuditEntry:
    tenant_id: UUID
    actor_id: UUID | None
    action: str
    outcome: str = AuditOutcome.SUCCESS
    resource_type: str | None = None
    resource_id: UUID | None = None
    request_id: str | None = None
    ip: str | None = None
    user_agent: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)
    id: UUID = field(default_factory=Uuid7.new)
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def __post_init__(self) -> None:
        if self.outcome not in AUDIT_OUTCOMES:
            raise AuditError(f"unknown audit outcome: {self.outcome}")
        if not self.action:
            raise AuditError("audit action is required")


@dataclass(frozen=True)
class AuditQuery:
    action: str | None = None
    resource_type: str | None = None
    resource_id: UUID | None = None
    outcome: str | None = None
    created_from: datetime | None = None
    created_to: datetime | None = None
    limit: int = 50
    offset: int = 0

    def __post_init__(self) -> None:
        if (
            self.created_from is not None
            and self.created_to is not None
            and self.created_from > self.created_to
        ):
            raise AuditError("created_from must not be after created_to")
