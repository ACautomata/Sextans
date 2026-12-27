from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from application.events.model import DispatchResult, EventInput
from application.session.confirmation import (
    ConfirmationConflict,
    ConfirmationNotFound,
    ConfirmationOutsideTask,
    ConfirmationRequest,
    PendingConfirmation,
)
from django.db import IntegrityError, transaction
from sextans.common import Uuid7
from sextans.contracts import ActorKind, InterruptAction, InterruptResponse

from adapter.db.event_repository import DjangoEventRepository
from adapter.db.session.models import InterruptResume, ReviewConfirmation, Session, Teammate


class DjangoConfirmationRepository:
    @staticmethod
    def _domain(row: ReviewConfirmation) -> PendingConfirmation:
        return PendingConfirmation(
            id=row.id,
            tenant_id=row.tenant_id,
            session_id=row.session_id,
            interrupt_id=row.interrupt_id,
            actor_kind=row.actor_kind,
            actor_id=row.actor_id,
            run_id=row.run_id,
            user_id=row.user_id,
            reviews=tuple(row.reviews or []),
            version=row.version,
            status=row.status,
            decided_by=row.decided_by,
            decision=row.decision,
            resume_run_id=row.resume_run_id,
        )

    def decide(
        self,
        interrupt_id: str,
        request: ConfirmationRequest,
        now: datetime,
    ) -> tuple[PendingConfirmation, str, bool | DispatchResult]:
        with transaction.atomic(using="session"):
            row = (
                ReviewConfirmation.objects.using("session")
                .select_for_update()
                .filter(interrupt_id=interrupt_id)
                .first()
            )
            if row is None:
                raise ConfirmationNotFound("interrupt not pending")
            if row.session_id != request.session_id or row.tenant_id != request.tenant_id:
                raise ConfirmationOutsideTask("confirmation belongs to another research task")
            confirmation = self._domain(row)
            if confirmation.authorize(request) is not None:
                return confirmation, confirmation.resume_run_id or "", True
            events = DjangoEventRepository()
            teammate = None
            if ActorKind.is_teammate(row.actor_kind):
                teammate = (
                    Teammate.objects.using("session")
                    .select_for_update()
                    .filter(
                        task_id=row.session_id,
                        tenant_id=row.tenant_id,
                        actor_id=row.actor_id,
                        run_id=row.run_id,
                        status="waiting",
                    )
                    .first()
                )
                if teammate is None:
                    raise ConfirmationConflict("confirmation is no longer pending")
            else:
                task = (
                    Session.objects.using("session")
                    .select_for_update()
                    .get(id=row.session_id, tenant_id=row.tenant_id)
                )
                if task.kind != "research_task" or events.interrupted_owner(task) != row.run_id:
                    raise ConfirmationConflict("confirmation no longer owns the interrupted run")
            run_id = str(Uuid7.new())
            if teammate is not None:
                # The decision reserves the actor before its Outbox is delivered.
                # Otherwise queued mailbox work can steal the actor and make the
                # authorized resume lose the runtime's single-run lease.
                teammate.status = "executing"
                teammate.run_id = run_id
                teammate.updated_at = now
                teammate.save(using="session", update_fields=["status", "run_id", "updated_at"])
            decision = {
                **request.decision.response,
                "fingerprint": request.decision.fingerprint(),
                "idempotency_key": request.decision.idempotency_key,
            }
            row.status = "decided"
            row.decision = decision
            row.decided_by = request.user_id
            row.decided_at = now
            row.resume_run_id = run_id
            row.version += 1
            row.save(
                using="session",
                update_fields=[
                    "status",
                    "decision",
                    "decided_by",
                    "decided_at",
                    "resume_run_id",
                    "version",
                ],
            )
            try:
                InterruptResume.objects.using("session").create(
                    id=Uuid7.new(),
                    tenant_id=row.tenant_id,
                    session_id=row.session_id,
                    interrupt_id=row.interrupt_id,
                    idempotency_key=request.decision.idempotency_key,
                    run_id=run_id,
                    created_at=now,
                )
            except IntegrityError as exc:
                raise ConfirmationConflict("idempotency key was already used") from exc
            response = InterruptResponse.model_validate(
                {
                    key: value
                    for key, value in decision.items()
                    if key in {"action", "args", "edits"}
                }
            )
            event = EventInput(
                research_task_id=row.session_id,
                actor_kind="user",
                actor_id=str(request.user_id),
                type=(
                    "interrupt.rejected"
                    if response.action == InterruptAction.REJECT
                    else "interrupt.confirmed"
                ),
                correlation_id=interrupt_id,
                event_id=f"interrupt:{request.decision.idempotency_key}",
                causal_id=row.run_id,
                payload={
                    "interrupt_id": interrupt_id,
                    "idempotency_key": request.decision.idempotency_key,
                    "response": response.model_dump(mode="json"),
                    **self._domain(row).payload(request),
                },
            )
            events.receive(event)
            receipt = (
                events.dispatch_confirmation(row.session_id, run_id, event)
                if ActorKind.is_teammate(row.actor_kind)
                else events.dispatch(row.session_id, run_id)
            )
            if (
                receipt.request is None
                or receipt.request.resume is None
                or receipt.request.resume.interrupt_id != interrupt_id
                or receipt.request.resume.idempotency_key != request.decision.idempotency_key
            ):
                raise ConfirmationConflict("interrupt is not dispatchable")
            return self._domain(row), run_id, DispatchResult(run_id=run_id, started=True, queued=0)

    def find_pending(self, session_id: UUID, actor_id: str) -> PendingConfirmation | None:
        row = (
            ReviewConfirmation.objects.using("session")
            .filter(session_id=session_id, actor_id=actor_id, status="pending")
            .order_by("-created_at")
            .first()
        )
        return self._domain(row) if row else None

    def list_pending(self, session_id: UUID) -> list[PendingConfirmation]:
        return [
            self._domain(row)
            for row in ReviewConfirmation.objects.using("session")
            .filter(session_id=session_id, status="pending")
            .order_by("created_at")
        ]

    def record_requested(self, event: Any) -> None:
        data = event.data
        with transaction.atomic(using="session"):
            task = Session.objects.using("session").get(id=event.session_id)
            if task.kind != "research_task":
                return
            teammate = None
            if ActorKind.is_teammate(data.get("actor_kind")):
                teammate = (
                    Teammate.objects.using("session")
                    .select_for_update()
                    .filter(
                        id=data.get("teammate_id"),
                        task_id=event.session_id,
                        tenant_id=data.get("tenant_id"),
                        actor_id=data.get("actor_id"),
                        run_id=data.get("run_id"),
                    )
                    .first()
                )
                if teammate is None or teammate.status in {"cancelled", "failed", "completed"}:
                    return
            user_id = data.get("user_id") or (teammate.user_id if teammate else task.user_id)
            binding = {
                "tenant_id": UUID(str(data["tenant_id"])),
                "session_id": task.id,
                "user_id": UUID(str(user_id)),
                "actor_kind": data.get("actor_kind", "main_assistant"),
                "actor_id": data.get("actor_id", "main"),
                "run_id": data["run_id"],
                "reviews": data.get("reviews", []),
            }
            confirmation, created = ReviewConfirmation.objects.using("session").get_or_create(
                interrupt_id=data["interrupt_id"],
                defaults={
                    "id": Uuid7.new(),
                    **binding,
                    "created_at": datetime.now(UTC),
                    "updated_at": datetime.now(UTC),
                },
            )
            if not created:
                # A crash before the audit append must not prevent replay or reopen the gate.
                if any(getattr(confirmation, key) != value for key, value in binding.items()):
                    raise ConfirmationConflict("interrupt identity was already used")
                return
            if teammate is not None:
                teammate.status = "waiting"
                teammate.updated_at = datetime.now(UTC)
                teammate.save(using="session", update_fields=["status", "updated_at"])

    def record_resolved(self, event: Any) -> None:
        data = event.data
        with transaction.atomic(using="session"):
            row = (
                ReviewConfirmation.objects.using("session")
                .select_for_update()
                .filter(interrupt_id=data["interrupt_id"], status="decided")
                .first()
            )
            if row is None:
                return
            row.status = "resolved"
            row.updated_at = datetime.now(UTC)
            row.save(using="session", update_fields=["status", "updated_at"])
