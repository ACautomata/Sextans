from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from sextans_contracts import ActorKind

from application.events.model import DispatchResult
from application.session.model import InterruptNotPending


class ConfirmationNotFound(InterruptNotPending):
    pass


class ConfirmationConflict(InterruptNotPending):
    pass


class ConfirmationOutsideTask(InterruptNotPending):
    """The interrupt exists but belongs to another task/tenant than the request URL."""


@dataclass(frozen=True)
class ConfirmationDecision:
    action: str
    response: dict[str, Any]
    idempotency_key: str

    def fingerprint(self) -> str:
        canonical = json.dumps(self.response, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()


@dataclass(frozen=True)
class ConfirmationRequest:
    session_id: UUID
    tenant_id: UUID
    user_id: UUID
    expected_version: int
    decision: ConfirmationDecision


@dataclass(frozen=True)
class PendingConfirmation:
    id: UUID
    tenant_id: UUID
    session_id: UUID
    interrupt_id: str
    actor_kind: str
    actor_id: str
    run_id: str
    user_id: UUID
    reviews: tuple[dict[str, Any], ...]
    version: int
    status: str = "pending"
    decided_by: UUID | None = None
    decision: dict[str, Any] | None = None
    resume_run_id: str | None = None

    def authorize(self, request: ConfirmationRequest) -> PendingConfirmation | None:
        if self.session_id != request.session_id or self.tenant_id != request.tenant_id:
            raise ConfirmationOutsideTask("confirmation belongs to another research task")
        if self.status in {"decided", "resolved"}:
            if self.decided_by != request.user_id:
                raise ConfirmationConflict("confirmation belongs to another user")
            if (self.decision or {}).get("fingerprint") != request.decision.fingerprint():
                raise ConfirmationConflict("confirmation was already decided differently")
            if (self.decision or {}).get("idempotency_key") != request.decision.idempotency_key:
                raise ConfirmationConflict("idempotency key does not match the original decision")
            return self
        if self.status != "pending":
            raise ConfirmationConflict("confirmation is no longer pending")
        if self.version != request.expected_version:
            raise ConfirmationConflict("confirmation version is stale")
        if self.user_id != request.user_id:
            raise ConfirmationConflict("confirmation belongs to another user")
        return None

    def payload(self, request: ConfirmationRequest) -> dict[str, Any]:
        return {
            "decided_by": str(request.user_id),
            "confirmation_id": str(self.id),
            "confirmation_version": self.version,
            "actor_kind": self.actor_kind,
            "actor_id": self.actor_id,
            "execution_id": self.actor_id if ActorKind.is_teammate(self.actor_kind) else None,
            "run_id": self.run_id,
            "tool_call_ids": [str(item["tool_call_id"]) for item in self.reviews],
        }


class ConfirmationRepository(Protocol):
    def decide(
        self,
        interrupt_id: str,
        request: ConfirmationRequest,
        now: datetime,
    ) -> tuple[PendingConfirmation, str, bool | DispatchResult]: ...

    def find_pending(self, session_id: UUID, actor_id: str) -> PendingConfirmation | None: ...

    def list_pending(self, session_id: UUID) -> list[PendingConfirmation]: ...

    def record_requested(self, event: Any) -> None: ...

    def record_resolved(self, event: Any) -> None: ...
