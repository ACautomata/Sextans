from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from application import clock
from application.events.model import (
    DispatchDecision,
    EventInput,
    EventReceiptFactory,
    MainRunPolicy,
    ReceivedEvent,
)
from application.events.use_case import RuntimeRequestDispatch
from application.session.model import Session as DomainSession
from django.conf import settings
from django.db import transaction
from django.db.models import Exists, Max, Q
from django.db.models.fields.json import KT
from django.db.models.functions import Greatest
from sextans.common import Uuid7
from sextans.contracts import (
    ActorKind,
    EventActor,
    EventEnvelope,
    OperationWakeup,
    ReviewMode,
    RuntimeMessage,
    RuntimeResumeRequest,
    RuntimeRunRequest,
)

from adapter.db.goal_safety import GoalSafety
from adapter.db.identity.models import User
from adapter.db.session.models import (
    GOAL_TERMINAL,
    Goal,
    GoalCall,
    InboxReceipt,
    Message,
    ReviewConfirmation,
    Session,
    TaskEvent,
    TaskEventOutbox,
    Teammate,
)
from adapter.db.teammate_cancel import TeammateCancelRequests


class DjangoEventRepository:
    @staticmethod
    def _envelope(row: TaskEvent) -> EventEnvelope:
        return EventEnvelope(
            schema_version=row.schema_version,
            event_id=row.event_id,
            research_task_id=row.task_id,
            actor=EventActor(kind=row.actor_kind, id=row.actor_id),
            sequence=row.sequence,
            causal_id=row.causal_id,
            correlation_id=row.correlation_id,
            occurred_at=row.occurred_at,
            type=row.event_type,
            payload=row.payload or {},
        )

    def receive(self, event: EventInput) -> ReceivedEvent:
        with transaction.atomic(using="session"):
            task = (
                Session.objects.using("session").select_for_update().get(id=event.research_task_id)
            )
            if event.type == "run.cancel_requested":
                # Stops originally used a global key. A retry after an upgrade
                # must still target the original run, only within the same task.
                existing = TaskEvent.objects.using("session").filter(
                    task_id=task.id,
                    event_type=event.type,
                    correlation_id=event.correlation_id,
                    event_id__in=[event.event_id, f"cancel:{event.correlation_id}"],
                ).first()
            else:
                existing = (
                    TaskEvent.objects.using("session").filter(event_id=event.event_id).first()
                )
            if existing is not None:
                return ReceivedEvent(self._envelope(existing), duplicate=True)
            if event.type in {
                "mcp.operation.completed",
                "mcp.operation.failed",
                "teammate.completed",
                "teammate.failed",
                "teammate.cancelled",
            }:
                operation_id = event.payload.get("operation_id")
                terminal = (
                    TaskEvent.objects.using("session")
                    .filter(
                        task_id=task.id,
                        event_type__in=[
                            "mcp.operation.completed",
                            "mcp.operation.failed",
                            "teammate.completed",
                            "teammate.failed",
                            "teammate.cancelled",
                        ],
                        payload__operation_id=operation_id,
                    )
                    .first()
                )
                if terminal is not None:
                    return ReceivedEvent(self._envelope(terminal), duplicate=True)
            sequence = (
                TaskEvent.objects.using("session")
                .filter(task_id=task.id)
                .aggregate(last=Max("sequence"))["last"]
                or 0
            ) + 1
            envelope = EventReceiptFactory.envelope(event, sequence)
            row = TaskEvent.objects.using("session").create(
                event_id=envelope.event_id,
                tenant_id=task.tenant_id,
                task_id=task.id,
                actor_kind=envelope.actor.kind,
                actor_id=envelope.actor.id,
                sequence=envelope.sequence,
                causal_id=envelope.causal_id,
                correlation_id=envelope.correlation_id,
                occurred_at=envelope.occurred_at,
                schema_version=envelope.schema_version,
                event_type=envelope.type,
                payload=envelope.payload,
                received_at=datetime.now(UTC),
            )
            InboxReceipt.objects.using("session").create(
                event_id=row.event_id,
                tenant_id=task.tenant_id,
                task_id=task.id,
                received_at=datetime.now(UTC),
            )
        return ReceivedEvent(envelope)

    @classmethod
    def goal_changed(cls, goal, text=None):
        change = EventInput(
            research_task_id=goal.session_id, actor_kind="system", actor_id="goal",
            type="goal.changed", correlation_id=str(goal.id),
            payload={"goal_id": str(goal.id), "status": goal.status, "used": goal.used},
        )
        if text:
            message = Message.append(
                tenant_id=goal.tenant_id, session_id=goal.session_id, role="assistant",
                content=[{"type": "text", "text": text}], now=change.occurred_at,
                event_id=change.event_id,
            )
            change.payload.update(
                message_id=str(message.id), seq=message.seq, content=message.content
            )
        cls().receive_notification(change)

    @classmethod
    def wait_goal(cls, session_id):
        goal = Goal.objects.filter(session_id=session_id, status="running").first()
        if goal:
            goal.status = "waiting"
            goal.save(update_fields=["status", "updated_at"])
            cls.goal_changed(goal, "自主目标等待结果或人工确认。")

    def continue_goal(self, task: DomainSession, run_id: str) -> None:
        """Called under the session lock after the idle transition and safety checks."""
        goal = Goal.objects.filter(
            session_id=task.id, tenant_id=task.tenant_id, status="running"
        ).first()
        if not goal or task.waiting_for:
            return
        if InboxReceipt.objects.filter(
            task_id=task.id, status="received", event__event_type="user.message.received"
        ).exists():
            return
        self.receive(
            EventInput(
                research_task_id=task.id,
                actor_kind="system",
                actor_id="goal",
                type="goal.started",
                event_id=f"goal-continue:{goal.id}:{run_id}",
                causal_id=run_id,
                correlation_id=str(goal.id),
                payload={
                    "goal_id": str(goal.id),
                    "generation": goal.generation,
                    "revision": goal.revision,
                },
            )
        )

    def receive_notification(self, event: EventInput) -> ReceivedEvent:
        """Acknowledge a durable notification without dispatching another model run."""
        with transaction.atomic(using="session"):
            received = self.receive(event)
            InboxReceipt.objects.using("session").filter(event_id=event.event_id).update(
                status="processed",
                processed_at=datetime.now(UTC),
                claimed_at=None,
                claim_token=None,
            )
            return received

    @classmethod
    def outstanding_operations(cls, task: Session) -> list[str]:
        pending = task.waiting_for
        if not pending:
            return []
        received = InboxReceipt.objects.filter(task=task, status="received").select_related("event")
        done = {
            row.event.payload["operation_id"]
            for row in received
            if MainRunPolicy.matching_wait(pending, cls._envelope(row.event))
        }
        return [item["operation_id"] for item in pending if item["operation_id"] not in done]

    def wait_for_operations(self, task_id: UUID, run_id: str, event: EventInput) -> ReceivedEvent:
        """Release the run lease and record its durable wait in one local transaction."""
        with transaction.atomic(using="session"):
            received = self.receive(event)
            task = Session.objects.using("session").select_for_update().get(id=task_id)
            if task.active_run_id == run_id and task.run_state == "running":
                GoalSafety(task, run_id, self).finish(waits=event.payload.get("operation_ids", []))
                self.wait_goal(task.id)
                task.run_state = "waiting"
                task.active_run_id = None
                task.run_claimed_at = None
                task.waiting_for = [
                    {"operation_id": item} for item in event.payload.get("operation_ids", [])
                ]
                task.updated_at = datetime.now(UTC)
                task.save(
                    using="session",
                    update_fields=[
                        "run_state",
                        "active_run_id",
                        "run_claimed_at",
                        "waiting_for",
                        "updated_at",
                    ],
                )
            TaskEventOutbox.objects.using("session").get_or_create(
                idempotency_key=f"main-wait:{event.event_id}",
                defaults={
                    "id": Uuid7.new(),
                    "tenant_id": task.tenant_id,
                    "task": task,
                    "event_type": "main.wait_requested",
                    "payload": {"event_id": event.event_id, "run_id": run_id},
                    "created_at": datetime.now(UTC),
                },
            )
        return received

    def interrupted_owner(self, task: Session) -> str | None:
        """Read under the task lock. Finishing a turn releases the lease but keeps its gate."""
        if task.run_state != "interrupted":
            return None
        if task.active_run_id is not None:
            return task.active_run_id
        released = (
            TaskEvent.objects.using("session")
            .filter(task_id=task.id, event_type="main.interrupt_released")
            .order_by("-sequence")
            .values_list("causal_id", flat=True)
            .first()
        )
        if released is not None:
            return released
        # Pre-upgrade tasks have no release notification. Teammate resumes use
        # the same Outbox event type and must not replace the main actor.
        return (
            TaskEventOutbox.objects.using("session")
            .filter(task_id=task.id, event_type="main.run.requested")
            .filter(
                Q(payload__request__resume=None)
                | Q(payload__request__resume__actor_kind=ActorKind.MAIN_ASSISTANT)
            )
            .order_by("-created_at", "-id")
            .values_list(KT("payload__run_id"), flat=True)
            .first()
        )

    def list_pending_task_events(self, limit: int = 50) -> list[ReceivedEvent]:
        rows = (
            TaskEvent.objects.using("session")
            .filter(published_at__isnull=True)
            .order_by("task_id", "sequence")[:limit]
        )
        return [ReceivedEvent(self._envelope(row)) for row in rows]

    def mark_task_event_published(self, event_id: str) -> None:
        TaskEvent.objects.using("session").filter(event_id=event_id).update(
            published_at=datetime.now(UTC)
        )

    def events_for_task(self, task_id: UUID) -> list[EventEnvelope]:
        rows = TaskEvent.objects.using("session").filter(task_id=task_id).order_by("sequence")
        return [self._envelope(row) for row in rows]

    @classmethod
    def pause_unmetered(cls, goal):
        if goal.budget and goal.status not in GOAL_TERMINAL:
            goal.safety["notice"] = GoalCall.UNMETERED
            goal.save(update_fields=["safety", "updated_at"])
            if goal.status in {"running", "waiting"}:
                cls.pause_for_budget(goal)

    @classmethod
    def pause_for_budget(cls, goal):
        goal.safety["budget_pause"] = True
        goal.save(update_fields=["safety"])
        cls.halt_goal(goal, "paused")

    @classmethod
    def check_missing_usage(cls, goal):
        # An abandoned admission may still receive a late settlement. Its age
        # does not tell us whether a provider completed without usage.
        if goal.budget and GoalCall.unresolved(goal):
            cls.pause_unmetered(goal)

    @staticmethod
    def halt_goal(goal: Goal, status: str, *, announce=True) -> None:
        goal.status = status
        goal.generation += 1
        goal.save(update_fields=["status", "generation", "updated_at"])
        text = "自主目标已取消。" if status == "cancelled" else "自主目标已暂停。" + goal.notice
        DjangoEventRepository.goal_changed(goal, text if announce else None)
        for teammate in Teammate.objects.filter(goal_id=goal.id, status="executing"):
            TeammateCancelRequests().queue(
                teammate_id=teammate.id,
                tenant_id=goal.tenant_id,
                task_id=goal.session_id,
                run_id=teammate.run_id,
                now=clock.CLOCK.now(),
            )

    def accept_stop(
        self, event: EventInput, local_stop: Callable[[], DomainSession | None] | None
    ) -> ReceivedEvent:
        """Commit ownerless cancellation and its receipt together under receive's task lock."""
        with transaction.atomic(using="session"):
            if event.causal_id is not None:
                received = self.receive(event)
            else:
                received = self.receive_notification(event)
            if received.duplicate:
                return received
            task = Session.objects.get(pk=event.research_task_id)
            if task.active_run_id != event.causal_id:
                return received
            goal = Goal.objects.filter(
                session=task, status__in=["running", "waiting"]
            ).first()
            if goal:
                self.halt_goal(goal, "paused")
            elif event.causal_id is None and local_stop is not None:
                local_stop()
            return received

    def has_pending_run(self, run_id: str | None) -> bool:
        return run_id is not None and TaskEventOutbox.objects.using("session").filter(
            idempotency_key=f"main-run:{run_id}", published_at__isnull=True
        ).exists()

    def _settle_stops(self, task: Session, receipts: list[InboxReceipt]) -> None:
        """Recover a stopped, lost run under dispatch's session row lock."""
        stops = [r for r in receipts if r.event.event_type == "run.cancel_requested"]
        if not stops:
            return
        now = datetime.now(UTC)
        if task.run_state == "running" and task.active_run_id is not None and any(
            stop.event.causal_id == task.active_run_id for stop in stops
        ):
            # A pending Outbox includes a transport call already in flight.
            # Leave the receipt pending for the next worker pass in either case.
            if not MainRunPolicy.lease_expired(
                task.run_claimed_at or task.updated_at, now, settings.SESSION_RUN_LEASE_SECONDS
            ) or self.has_pending_run(task.active_run_id):
                return
            task.run_state = "cancelled"
            task.active_run_id = task.run_claimed_at = None
            task.waiting_for = []
            task.updated_at = now
            task.save(
                using="session",
                update_fields=[
                    "run_state", "active_run_id", "run_claimed_at", "waiting_for", "updated_at"
                ],
            )
        # Stop requests are control records, not input for the next turn.
        InboxReceipt.objects.using("session").filter(
            event_id__in=[stop.event_id for stop in stops]
        ).update(status="processed", processed_at=now)

    def _main_receipts(self, task: Session, receipts: list[InboxReceipt]) -> list[InboxReceipt]:
        """Acknowledge independent actor decisions and superseded main gates."""
        discarded = set()
        owner = self.interrupted_owner(task)
        actors = {
            r.event.actor_id for r in receipts if ActorKind.is_teammate(r.event.actor_kind)
        }
        retired = set(
            Teammate.objects.filter(
                task=task, actor_id__in=actors,
                goal_id__in=Goal.objects.filter(session=task, status__in=GOAL_TERMINAL),
            ).values_list("actor_id", flat=True)
        )
        for receipt in receipts:
            event = receipt.event
            if event.actor_id in retired:
                discarded.add(event.event_id)
                continue
            if event.event_type == "goal.started" and not Goal.objects.filter(
                session_id=task.id, tenant_id=task.tenant_id, status="running",
                id=event.payload["goal_id"], generation=event.payload.get("generation", 0),
                **({"revision": event.payload["revision"]} if "revision" in event.payload else {}),
            ).exists():
                discarded.add(event.event_id)
            if event.event_type not in {"interrupt.confirmed", "interrupt.rejected"}:
                continue
            # Legacy ownerless gates have no causal ID. A named interruption
            # must match the run in both the envelope and the decision, if set.
            run_id = event.payload.get("run_id")
            if (
                ActorKind.is_teammate(event.payload.get("actor_kind"))
                or task.run_state != "interrupted"
                or event.causal_id is not None and event.causal_id != owner
                or owner is not None and (run_id or event.causal_id) != owner
            ):
                discarded.add(receipt.event_id)
        if discarded:
            InboxReceipt.objects.using("session").filter(
                task_id=task.id, event_id__in=discarded
            ).update(status="processed", processed_at=datetime.now(UTC))
        return [receipt for receipt in receipts if receipt.event_id not in discarded]

    def dispatch(self, task_id: UUID, run_id: str) -> DispatchDecision:
        """Atomically deduplicate, update the run lease and record a run request."""
        with transaction.atomic(using="session"):
            task = Session.objects.using("session").select_for_update().get(id=task_id)
            if task.kind != "research_task":
                return DispatchDecision(run_id=run_id)
            receipts = list(
                InboxReceipt.objects.using("session")
                .filter(task_id=task_id, status="received")
                .select_related("event")
                .order_by("event__sequence")
            )
            self._settle_stops(task, receipts)
            receipts = self._main_receipts(task, receipts)
            if not receipts or not MainRunPolicy.can_start(task.run_state):
                return DispatchDecision(run_id=run_id)
            pending = list(task.waiting_for or [])
            goal = Goal.objects.filter(
                session=task, status__in=["paused", "blocked", "waiting", "running"]
            ).first()
            held = bool(
                goal
                and (
                    goal.status in {"paused", "blocked"}
                    or goal.safety.get("retry_at", 0) > clock.CLOCK.timestamp()
                )
            )
            if held:
                receipts = [
                    item for item in receipts if item.event.event_type == "user.message.received"
                ]
            if task.run_state == "cancelled" and not any(
                receipt.event.event_type
                in {"user.message.received", "collaboration.message.received", "goal.started"}
                for receipt in receipts
            ):
                return DispatchDecision(run_id=run_id)
            selected = self._selected(receipts, task.run_state, pending)
            if goal and goal.status == "waiting" and pending and task.run_state == "waiting":
                # The runtime resumes a tool batch as one turn. Keep partial results
                # in the inbox until every pending tool has a matching receipt.
                matches = {
                    item.event_id: item.event.payload["operation_id"]
                    for item in receipts
                    if MainRunPolicy.matching_wait(pending, self._envelope(item.event))
                }
                selected = [
                    item.event_id for item in receipts
                    if item.event.event_type == "user.message.received"
                ]
                if {item["operation_id"] for item in pending} == set(matches.values()):
                    selected.extend(matches)
            if not selected:
                return DispatchDecision(run_id=run_id, goal_held=held)
            run_id = self._reserved_decision_run_id(task, receipts, selected) or run_id
            if goal and goal.status == "waiting" and any(
                receipt.event_id in selected and (
                    MainRunPolicy.matching_wait(pending, self._envelope(receipt.event))
                    or receipt.event.event_type in {"interrupt.confirmed", "interrupt.rejected"}
                )
                for receipt in receipts
            ):
                goal.status = "running"
                goal.save(update_fields=["status", "updated_at"])
                self.goal_changed(goal, "自主目标已恢复。")
            by_id = {receipt.event_id: receipt for receipt in receipts}
            consumed = set(selected)
            if task.run_state not in {"waiting", "interrupted"}:
                consumed.update(
                    receipt.event_id
                    for receipt in receipts
                    if receipt.event.event_type
                    in {"user.message.received", "collaboration.message.received"}
                )
            if task.run_state == "interrupted":
                consumed.intersection_update(selected)
            request = self._request(
                task,
                [
                    by_id[event_id]
                    for event_id in sorted(consumed, key=lambda item: by_id[item].event.sequence)
                ],
                run_id,
            )
            TaskEventOutbox.objects.using("session").create(
                id=Uuid7.new(),
                tenant_id=task.tenant_id,
                task=task,
                event_type="main.run.requested",
                idempotency_key=f"main-run:{run_id}",
                payload={"run_id": run_id, "request": request.model_dump(mode="json")},
                created_at=datetime.now(UTC),
            )
            InboxReceipt.objects.using("session").filter(
                task_id=task_id, event_id__in=consumed
            ).update(
                status="processed",
                processed_at=datetime.now(UTC),
                claim_token=run_id,
            )
            if task.run_state == "waiting":
                task.waiting_for = [
                    item
                    for item in pending
                    if item.get("operation_id")
                    not in {
                        receipt.event.payload.get("operation_id")
                        for receipt in receipts
                        if receipt.event_id in consumed
                    }
                ]
            waiting_ids = {
                receipt.event_id
                for receipt in receipts
                if receipt.event.event_type == "main.wait_requested"
            }
            if waiting_ids:
                TaskEventOutbox.objects.using("session").filter(
                    task_id=task.id,
                    event_type="main.wait_requested",
                    published_at__isnull=True,
                    payload__event_id__in=waiting_ids,
                ).update(published_at=datetime.now(UTC))
            task.run_state = "running"
            task.active_run_id = run_id
            task.run_claimed_at = datetime.now(UTC)
            task.updated_at = datetime.now(UTC)
            task.save(
                using="session",
                update_fields=[
                    "run_state",
                    "active_run_id",
                    "run_claimed_at",
                    "waiting_for",
                    "updated_at",
                ],
            )
            return DispatchDecision(run_id=run_id, request=request)

    def _reserved_decision_run_id(
        self, task: Session, receipts: list[InboxReceipt], selected: list[str]
    ) -> str | None:
        """Reuse the run id a human decision reserved before the goal gate deferred it."""
        chosen = set(selected)
        decisions = sorted(
            (
                receipt
                for receipt in receipts
                if receipt.event_id in chosen
                and receipt.event.event_type in {"interrupt.confirmed", "interrupt.rejected"}
            ),
            key=lambda receipt: receipt.event.sequence,
        )
        if not decisions:
            return None
        interrupt_id = decisions[-1].event.payload.get("interrupt_id")
        if not interrupt_id:
            return None
        reserved = (
            ReviewConfirmation.objects.using("session")
            .filter(
                session_id=task.id,
                tenant_id=task.tenant_id,
                interrupt_id=interrupt_id,
                status__in=["decided", "resolved"],
                resume_run_id__isnull=False,
            )
            .values_list("resume_run_id", flat=True)
            .first()
        )
        if not reserved:
            return None
        if TaskEventOutbox.objects.using("session").filter(
            idempotency_key=f"main-run:{reserved}"
        ).exists():
            return None
        return reserved

    def dispatch_confirmation(
        self, task_id: UUID, run_id: str, event: EventInput
    ) -> DispatchDecision:
        """Queue a teammate resume without claiming the independent main run lease."""
        task = Session.objects.using("session").get(id=task_id)
        resume = RuntimeResumeRequest(
            session_id=task_id,
            tenant_id=task.tenant_id,
            user_id=UUID(event.payload["decided_by"]),
            interrupt_id=event.payload["interrupt_id"],
            idempotency_key=event.payload["idempotency_key"],
            response=event.payload["response"],
            request_id=run_id,
            run_id=run_id,
            execution_id=event.payload["execution_id"],
            actor_kind=event.payload["actor_kind"],
            actor_id=event.payload["actor_id"],
            confirmation=(
                {
                    "confirmation_id": event.payload["confirmation_id"],
                    "confirmation_version": event.payload["confirmation_version"] - 1,
                    "resolved_version": event.payload["confirmation_version"],
                    "decided_by": event.payload["decided_by"],
                    "original_run_id": event.payload["run_id"],
                    "tool_call_ids": event.payload["tool_call_ids"],
                }
                if event.payload.get("confirmation_id") is not None
                else None
            ),
        )
        request = RuntimeRunRequest(
            session_id=task_id,
            tenant_id=task.tenant_id,
            user_id=resume.user_id,
            session_kind="research_task",
            resume=resume,
            request_id=run_id,
            run_id=run_id,
        )
        TaskEventOutbox.objects.using("session").create(
            id=Uuid7.new(),
            tenant_id=task.tenant_id,
            task=task,
            event_type="main.run.requested",
            idempotency_key=f"main-run:{run_id}",
            payload={"run_id": run_id, "request": request.model_dump(mode="json")},
            created_at=datetime.now(UTC),
        )
        return DispatchDecision(run_id=run_id, request=request)

    @classmethod
    def _selected(
        cls,
        receipts: list[InboxReceipt],
        run_state: str,
        pending: list[dict[str, Any]],
        waiting_ids: set[str] | None = None,
    ) -> list[str]:
        ordered = sorted(
            receipts,
            key=lambda receipt: (
                MainRunPolicy.priority(receipt.event.event_type),
                receipt.event.sequence,
            ),
        )
        if run_state == "interrupted":
            decisions = [
                receipt
                for receipt in ordered
                if receipt.event.event_type in {"interrupt.rejected", "interrupt.confirmed"}
            ]
            return [decisions[0].event_id] if decisions else []
        if run_state != "waiting":
            return [
                receipt.event_id
                for receipt in ordered
                if receipt.event.event_type in MainRunPolicy.MAIN_RUN_TRIGGERS
                and (
                    receipt.event.event_type
                    not in {
                        "mcp.operation.completed",
                        "mcp.operation.failed",
                        "teammate.completed",
                        "teammate.failed",
                        "teammate.cancelled",
                    }
                    or (
                        pending
                        and MainRunPolicy.matching_wait(pending, cls._envelope(receipt.event))
                    )
                )
            ]
        return [
            receipt.event_id
            for receipt in ordered
            if receipt.event.event_type
            in {
                "user.message.received",
                "collaboration.message.received",
            }
            or MainRunPolicy.matching_wait(pending, cls._envelope(receipt.event))
        ]

    @staticmethod
    def _request(task: Session, receipts: list[InboxReceipt], run_id: str) -> RuntimeRunRequest:
        users = [
            receipt
            for receipt in receipts
            if receipt.event.event_type
            in {
                "user.message.received",
                "collaboration.message.received",
                "team.task.completed",
                "team.task.failed",
                "team.task.cancelled",
            }
        ]
        wakeups = [
            receipt
            for receipt in receipts
            if receipt.event.event_type
            in {
                "mcp.operation.completed",
                "mcp.operation.failed",
                "teammate.completed",
                "teammate.failed",
                "teammate.cancelled",
            }
        ]
        decisions = [
            receipt
            for receipt in receipts
            if receipt.event.event_type in {"interrupt.confirmed", "interrupt.rejected"}
        ]
        decision = decisions[-1] if decisions else None
        resume = None
        if decision is not None:
            resume = RuntimeResumeRequest(
                session_id=task.id,
                tenant_id=task.tenant_id,
                user_id=UUID(decision.event.payload.get("decided_by") or str(task.user_id)),
                interrupt_id=decision.event.payload["interrupt_id"],
                idempotency_key=decision.event.payload["idempotency_key"],
                response=decision.event.payload["response"],
                request_id=run_id,
                run_id=run_id,
                execution_id=decision.event.payload.get("execution_id"),
                actor_kind=decision.event.payload.get("actor_kind", "main_assistant"),
                actor_id=decision.event.payload.get("actor_id", "main"),
                confirmation=(
                    {
                        "confirmation_id": decision.event.payload["confirmation_id"],
                        "confirmation_version": decision.event.payload["confirmation_version"] - 1,
                        "resolved_version": decision.event.payload["confirmation_version"],
                        "decided_by": decision.event.payload["decided_by"],
                        "original_run_id": decision.event.payload["run_id"],
                        "tool_call_ids": decision.event.payload["tool_call_ids"],
                    }
                    if decision.event.payload.get("confirmation_id") is not None
                    else None
                ),
            )
        # Deliver every claimed input, keeping the user's instructions last.
        users.sort(key=lambda item: item.event.event_type == "user.message.received")
        messages = []
        for receipt in users:
            content = receipt.event.payload.get("content") or [{"type": "text", "text": ""}]
            if receipt.event.event_type == "collaboration.message.received":
                data = receipt.event.payload.get("message") or receipt.event.payload
                content = [
                    {
                        "type": "text",
                        "text": (
                            "团队消息 "
                            f"{data.get('sender_actor_id')} → {data.get('recipient_actor_id')}"
                            f"（任务 {data.get('task_id')}）：{data.get('content')}"
                        ),
                    }
                ]
            elif receipt.event.event_type.startswith("team.task."):
                content = [
                    {
                        "type": "text",
                        "text": "团队任务状态更新："
                        + json.dumps(receipt.event.payload["task"], ensure_ascii=False),
                    }
                ]
            messages.append(RuntimeMessage(
                id=UUID(
                    receipt.event.payload.get("message_id")
                    or receipt.event.payload.get("task_id")
                    or receipt.event_id
                ),
                seq=receipt.event.payload.get("message_seq") or receipt.event.sequence,
                content=content,
            ))
        return RuntimeRunRequest(
            goal=Goal.current_data(task.tenant_id, task.id),
            session_id=task.id,
            tenant_id=task.tenant_id,
            user_id=task.user_id,
            session_kind=task.kind,
            message=messages[-1] if messages else None,
            preceding_messages=messages[:-1],
            request_id=run_id,
            review_mode=ReviewMode(task.review_mode),
            role=(
                User.objects.using("default")
                .filter(id=task.user_id, tenant_id=task.tenant_id, is_active=True)
                .values_list("role", flat=True)
                .first()
                or "viewer"
            ),
            run_id=run_id,
            resume=resume,
            wakeups=[
                OperationWakeup(
                    event_id=receipt.event_id,
                    operation_id=receipt.event.payload["operation_id"],
                    tool_call_id=receipt.event.payload["tool_call_id"],
                    tool_name=receipt.event.payload.get("tool_name", ""),
                    correlation_id=receipt.event.correlation_id,
                    status=(
                        "cancelled"
                        if receipt.event.event_type.endswith("cancelled")
                        else "completed"
                        if receipt.event.event_type.endswith("completed")
                        else "failed"
                    ),
                    output=receipt.event.payload.get("output"),
                    error=receipt.event.payload.get("error"),
                )
                for receipt in wakeups
            ],
        )

    def outbox_for_run(self, run_id: str) -> TaskEventOutbox | None:
        return (
            TaskEventOutbox.objects.using("session")
            .filter(idempotency_key=f"main-run:{run_id}")
            .first()
        )

    @staticmethod
    def request_for_outbox(row: TaskEventOutbox) -> RuntimeRunRequest:
        return RuntimeRunRequest.model_validate(row.payload["request"])

    def tasks_with_received_events(self) -> list[UUID]:
        return list(
            InboxReceipt.objects.using("session")
            .filter(status="received")
            .values_list("task_id", flat=True)
            .distinct()
        )

    def list_pending_outbox(self, limit: int = 50) -> list[TaskEventOutbox]:
        return list(
            TaskEventOutbox.objects.using("session")
            .filter(event_type="main.run.requested", published_at__isnull=True)
            .order_by("created_at")[:limit]
        )

    def mark_run_published(self, run_id: str) -> None:
        TaskEventOutbox.objects.using("session").filter(
            idempotency_key=f"main-run:{run_id}"
        ).update(published_at=datetime.now(UTC))

    def deliver_pending_run(self, run_id: str, deliver) -> bool:
        """Deliver one main-run Outbox row under a row lock.

        The synchronous API dispatcher and the background relay can both see the
        same pending row. Holding ``SELECT ... FOR UPDATE`` across the transport
        call (and publishing in the same transaction) makes one caller the sole
        deliverer; a delayed caller sees ``published_at`` after the lock is
        released and skips the duplicate start/resume request.
        """
        with transaction.atomic(using="session"):
            row = (
                TaskEventOutbox.objects.using("session")
                .select_for_update()
                .filter(idempotency_key=f"main-run:{run_id}")
                .first()
            )
            if row is None or row.published_at is not None:
                return False
            request = self.request_for_outbox(row)
            resume = request.resume
            owner = None
            should_deliver = True
            if resume is None or not ActorKind.is_teammate(resume.actor_kind):
                owner = Session.objects.using("session").filter(
                    id=row.task_id, kind="research_task", run_state="running", active_run_id=run_id
                )
                pending_stop = InboxReceipt.objects.using("session").filter(
                    task_id=row.task_id,
                    status="received",
                    event__event_type="run.cancel_requested",
                    event__causal_id=run_id,
                )
                should_deliver = owner.filter(~Exists(pending_stop)).exists()
            if owner is not None and request.goal:
                autonomous = not (request.message or request.wakeups or resume)
                if autonomous and should_deliver:
                    task = owner.select_for_update().first()
                    if task is None:
                        should_deliver = False
                    elif InboxReceipt.objects.filter(
                        task=task, status="received", event__event_type="user.message.received"
                    ).exists():
                        # The user turn will enqueue the next continuation on release.
                        owner.update(run_state="idle", active_run_id=None, run_claimed_at=None)
                        should_deliver = False
                current = Goal.current_data(row.tenant_id, row.task_id)
                if current and current["id"] == request.goal["id"]:
                    request.goal.update(used=current["used"], budget=current["budget"])
                if current != request.goal:
                    same = current and current["id"] == request.goal["id"]
                    if request.wakeups or resume or request.message is None:
                        should_deliver = False
                        # A pause can arrive after claim but before transport. Restore
                        # the exact dependency and receipt, never rerun its producer.
                        task = owner.select_for_update().first()
                        if task:
                            state = "idle"
                            if not same and request.message:
                                InboxReceipt.objects.filter(
                                    task=task, claim_token=run_id,
                                    event__event_type="user.message.received",
                                ).update(status="received", processed_at=None, claim_token=None)
                            if same and (request.wakeups or resume):
                                state = "interrupted" if resume else "waiting"
                                task.waiting_for.extend(
                                    {"operation_id": wake.operation_id}
                                    for wake in request.wakeups
                                )
                                InboxReceipt.objects.filter(
                                    task=task, claim_token=run_id,
                                ).update(status="received", processed_at=None, claim_token=None)
                                InboxReceipt.objects.filter(
                                    task=task, event__event_type="goal.started",
                                    status="received", event__payload__goal_id=current["id"],
                                ).update(status="processed", processed_at=datetime.now(UTC))
                            owner.update(
                                run_state=state, active_run_id=None,
                                run_claimed_at=None, waiting_for=task.waiting_for,
                            )
                    else:
                        request.goal = current if same else None
            if should_deliver:
                deliver(request)
            now = datetime.now(UTC)
            if owner is not None:
                # Even a retired delivery may have started remotely before a lost
                # ACK. Protect its current owner for one lease after the last attempt.
                owner.update(run_claimed_at=Greatest("run_claimed_at", now))
            TaskEventOutbox.objects.using("session").filter(id=row.id).update(published_at=now)
            return should_deliver

    def publish_pending(self, runtime, limit: int = 50) -> int:
        published = 0
        for row in self.list_pending_outbox(limit):
            run_id = str(row.payload.get("run_id") or "")
            if not run_id and row.idempotency_key.startswith("main-run:"):
                run_id = row.idempotency_key.removeprefix("main-run:")
            if not run_id:
                self.mark_failed(row.id)
                continue
            try:
                dispatch = RuntimeRequestDispatch(runtime)
                delivered = self.deliver_pending_run(
                    run_id,
                    lambda request, dispatch=dispatch: dispatch.deliver(request),
                )
            except Exception:
                self.mark_failed(row.id)
                continue
            if delivered:
                published += 1
        return published

    def mark_published(self, outbox_id: UUID) -> None:
        TaskEventOutbox.objects.using("session").filter(id=outbox_id).update(
            published_at=datetime.now(UTC)
        )

    def mark_failed(self, outbox_id: UUID) -> None:
        row = TaskEventOutbox.objects.using("session").get(id=outbox_id)
        row.attempts += 1
        row.save(using="session", update_fields=["attempts"])

    def release_run(self, task_id: UUID, run_id: str) -> None:
        with transaction.atomic(using="session"):
            released = Session.objects.using("session").filter(
                id=task_id,
                kind="research_task",
                active_run_id=run_id,
                run_state__in={"running", "interrupted", "waiting"},
            ).update(
                active_run_id=None,
                run_claimed_at=None,
                updated_at=datetime.now(UTC),
            )
            # The gate can be projected after its run has released the lease.
            # Preserve its owner atomically without scheduling another turn.
            if released and Session.objects.using("session").filter(
                id=task_id, kind="research_task", run_state="interrupted"
            ).exists():
                self.receive_notification(
                    EventInput(
                        research_task_id=task_id,
                        actor_kind=ActorKind.MAIN_ASSISTANT,
                        actor_id="main",
                        type="main.interrupt_released",
                        correlation_id=run_id,
                        event_id=f"interrupt-release:{task_id}:{run_id}",
                        causal_id=run_id,
                    )
                )
