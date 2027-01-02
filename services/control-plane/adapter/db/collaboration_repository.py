from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import UUID

from application.collaboration.board_use_case import UpdateBoardTask
from application.collaboration.model import (
    CollaborationActor,
    CollaborationConflict,
    CollaborationError,
    CollaborationScope,
    Teammate,
    TeammateAssignment,
    TeammateIdentity,
    TeammateProgress,
)
from application.events.model import EventInput
from application.events.use_case import ReceiveEvent
from django.db import transaction
from sextans.common import Uuid7
from sextans.contracts import (
    ActorKind,
    CreateTeammateInput,
    TeammateBudget,
    UpdateTeamTaskInput,
)

from adapter.db.archive.models import RawArchiveRecord
from adapter.db.board_repository import DjangoTeamBoardRepository
from adapter.db.event_repository import DjangoEventRepository
from adapter.db.session.models import Goal, Session, TaskEventOutbox, TeamTask
from adapter.db.session.models import Teammate as TeammateRow


class DjangoTeammateRepository:
    @staticmethod
    def _scope(row: TeammateRow) -> CollaborationScope:
        return CollaborationScope(row.tenant_id, row.user_id, row.task_id, row.role)

    @classmethod
    def _domain(cls, row: TeammateRow) -> Teammate:
        return Teammate(
            identity=TeammateIdentity(
                id=row.id,
                actor_id=row.actor_id,
                scope=cls._scope(row),
                idempotency_key=row.idempotency_key,
            ),
            assignment=TeammateAssignment(
                name=row.name,
                task=row.assignment,
                tools=tuple(row.tools),
                context_refs=tuple(row.context_refs),
                budget=TeammateBudget.model_validate(row.budget),
            ),
            progress=TeammateProgress(
                status=row.status,
                run_id=row.run_id,
                result=row.result,
                error=row.error,
                raw_record_refs=tuple(row.raw_record_refs),
                created_at=row.created_at,
                updated_at=row.updated_at,
            ),
        )

    @staticmethod
    def _fingerprint(request: CreateTeammateInput) -> str:
        return json.dumps(request.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)

    def create(
        self,
        scope: CollaborationScope,
        request: CreateTeammateInput,
        *,
        allowed_tools: tuple[str, ...] | None = None,
    ) -> Teammate:
        with transaction.atomic(using="session"):
            task = (
                Session.objects.using("session").select_for_update().get(id=scope.research_task_id)
            )
            if task.tenant_id != scope.tenant_id or task.user_id != scope.user_id:
                raise CollaborationConflict("research task scope mismatch")
            if allowed_tools is None or any(tool not in allowed_tools for tool in request.tools):
                raise CollaborationConflict("requested tools exceed the main assistant scope")
            if any(tool in {"create_teammate", "get_teammate"} for tool in request.tools):
                raise CollaborationConflict("teammates cannot create or inspect teammates")
            for reference in request.context_refs:
                if reference.startswith("raw:"):
                    try:
                        record_id = UUID(reference.removeprefix("raw:"))
                    except ValueError as exc:
                        raise CollaborationConflict("invalid raw context reference") from exc
                    if (
                        not RawArchiveRecord.objects.using("session")
                        .filter(
                            id=record_id,
                            tenant_id=scope.tenant_id,
                            session_id=task.id,
                            complete=True,
                        )
                        .exists()
                    ):
                        raise CollaborationConflict(
                            "context reference is outside the research task"
                        )
                else:
                    raise CollaborationConflict("unsupported context reference")
            existing = (
                TeammateRow.objects.using("session")
                .filter(task_id=task.id, idempotency_key=request.idempotency_key)
                .first()
            )
            if existing is not None:
                teammate = self._domain(existing)
                if not teammate.matches(request):
                    raise CollaborationConflict("idempotency key has a different assignment")
                return teammate
            active = (
                TeammateRow.objects.using("session")
                .filter(task_id=task.id, status__in=["created", "executing", "waiting"])
                .count()
            )
            if active >= 8:
                raise CollaborationConflict("the team permits at most eight active teammates")
            teammate = Teammate.create(scope, request)
            goal = Goal.current_data(task.tenant_id, task.id)
            if goal and goal["status"] in {"paused", "blocked"}:
                raise CollaborationConflict("goal is not running")
            row = TeammateRow.objects.using("session").create(
                goal_id=goal["id"] if goal else None,
                id=teammate.identity.id,
                tenant_id=scope.tenant_id,
                user_id=scope.user_id,
                task_id=task.id,
                actor_id=teammate.identity.actor_id,
                role=scope.role,
                name=teammate.assignment.name,
                assignment=teammate.assignment.task,
                tools=list(teammate.assignment.tools),
                context_refs=list(teammate.assignment.context_refs),
                budget=request.budget.model_dump(mode="json"),
                idempotency_key=request.idempotency_key,
                tool_call_id=request.tool_call_id,
                status="created",
                created_at=teammate.progress.created_at,
                updated_at=teammate.progress.updated_at,
            )
            DjangoEventRepository().receive_notification(
                EventInput(
                    research_task_id=task.id,
                    actor_kind="main_assistant",
                    actor_id="main",
                    type="teammate.created",
                    correlation_id=request.idempotency_key,
                    event_id=f"teammate-created:{row.id}",
                    payload={"teammate_id": str(row.id), "actor_id": row.actor_id},
                )
            )
            run_id = str(Uuid7.new())
            TaskEventOutbox.objects.using("session").create(
                id=Uuid7.new(),
                tenant_id=scope.tenant_id,
                task_id=task.id,
                event_type="teammate.run.requested",
                idempotency_key=f"teammate-run:{row.id}",
                payload={
                    "teammate_id": str(row.id),
                    "run_id": run_id,
                    "request_id": request.idempotency_key,
                    "tool_call_id": request.tool_call_id,
                },
                created_at=datetime.now(UTC),
            )
        return teammate

    def cancel(
        self, scope: CollaborationScope, teammate_id: UUID, now: datetime
    ) -> Teammate | None:
        with transaction.atomic(using="session"):
            row = (
                TeammateRow.objects.using("session")
                .select_for_update()
                .filter(
                    id=teammate_id,
                    task_id=scope.research_task_id,
                    tenant_id=scope.tenant_id,
                    user_id=scope.user_id,
                )
                .first()
            )
            if row is None:
                return None
            teammate = self._domain(row).finish("cancelled", now=now)
            if teammate.progress.status != row.status:
                row.status = teammate.progress.status
                row.updated_at = now
                row.save(using="session", update_fields=["status", "updated_at"])
                TaskEventOutbox.objects.using("session").get_or_create(
                    idempotency_key=f"teammate-cancel:{row.id}",
                    defaults={
                        "id": Uuid7.new(),
                        "tenant_id": row.tenant_id,
                        "task_id": row.task_id,
                        "event_type": "teammate.cancel.requested",
                        "payload": {"teammate_id": str(row.id), "run_id": row.run_id},
                        "created_at": now,
                    },
                )
            return teammate

    def for_goal(self, goal_id: UUID) -> list[Teammate]:
        rows = (
            TeammateRow.objects.using("session")
            .filter(goal_id=goal_id)
            .order_by("created_at")
        )
        return [self._domain(row) for row in rows]

    def save_retirement(self, goal_id: UUID, teammate: Teammate, now: datetime) -> None:
        with transaction.atomic(using="session"):
            row = (
                TeammateRow.objects.using("session")
                .select_for_update()
                .filter(id=teammate.identity.id)
                .first()
            )
            if row is None or self._domain(row).terminal:
                return
            row.status = teammate.progress.status
            row.updated_at = now
            row.save(using="session", update_fields=["status", "updated_at"])
            if teammate.started:
                TaskEventOutbox.objects.using("session").get_or_create(
                    idempotency_key=f"goal-stop:{goal_id}:{teammate.progress.run_id}",
                    defaults={
                        "id": Uuid7.new(),
                        "tenant_id": row.tenant_id,
                        "task_id": row.task_id,
                        "event_type": "teammate.cancel.requested",
                        "payload": {
                            "teammate_id": str(row.id),
                            "run_id": teammate.progress.run_id,
                        },
                        "created_at": now,
                    },
                )
            TaskEventOutbox.objects.using("session").filter(
                task_id=row.task_id,
                event_type="teammate.run.requested",
                published_at__isnull=True,
                payload__teammate_id=str(row.id),
            ).update(published_at=now)
            TaskEventOutbox.objects.using("session").filter(
                task_id=row.task_id,
                event_type="main.run.requested",
                published_at__isnull=True,
                payload__request__resume__actor_kind="teammate",
                payload__request__resume__actor_id=row.actor_id,
            ).update(published_at=now)

    def get(self, scope: CollaborationScope, teammate_id: UUID) -> Teammate | None:
        row = (
            TeammateRow.objects.using("session")
            .filter(
                id=teammate_id,
                task_id=scope.research_task_id,
                tenant_id=scope.tenant_id,
            )
            .first()
        )
        return self._domain(row) if row is not None else None

    def list(self, scope: CollaborationScope) -> list[Teammate]:
        rows = (
            TeammateRow.objects.using("session")
            .filter(task_id=scope.research_task_id, tenant_id=scope.tenant_id)
            .order_by("created_at")
        )
        return [self._domain(row) for row in rows]


class TeammateEventProjection:
    """Validates actor/run identity and commits terminal state with its durable event."""

    def __init__(self, events: DjangoEventRepository | None = None) -> None:
        self._events = events or DjangoEventRepository()

    def handle(self, event) -> None:
        if not self._handle(event):
            return
        if ActorKind.is_teammate(event.data.get("actor_kind")):
            self._project_team_task(event)

    def _handle(self, event) -> bool:
        if not ActorKind.is_teammate(event.data.get("actor_kind")):
            self._record_fact(event)
            return True
        teammate_id = event.data.get("teammate_id") or ActorKind.teammate_id_from_actor_id(
            str(event.data.get("actor_id", ""))
        )
        with transaction.atomic(using="session"):
            try:
                row = (
                    TeammateRow.objects.using("session")
                    .select_for_update()
                    .get(id=UUID(str(teammate_id)), task_id=event.session_id)
                )
            except (TeammateRow.DoesNotExist, ValueError):
                return False
            if row.actor_id != event.data.get("actor_id"):
                return False
            if row.run_id is not None and row.run_id != event.data.get("run_id"):
                return False
            if row.status in {"completed", "failed", "cancelled"}:
                return False
            if event.type == "session.status":
                status = event.data.get("status")
                if status == "running":
                    row.status = "executing"
                    row.run_id = event.data.get("run_id")
                elif status == "waiting":
                    row.status = "waiting"
                else:
                    return False
                row.updated_at = datetime.now(UTC)
                row.save(using="session", update_fields=["status", "run_id", "updated_at"])
                self._record_fact(event)
                return True
            if event.type != "run.completed":
                self._record_fact(event)
                return True
            status = {
                "completed": "completed",
                "error": "failed",
                "cancelled": "cancelled",
            }.get(event.data.get("status"))
            if status is None:
                if event.data.get("status") == "waiting":
                    row.status = "waiting"
                    row.updated_at = datetime.now(UTC)
                    row.save(using="session", update_fields=["status", "updated_at"])
                    self._record_fact(event)
                return True
            row.status = status
            row.result = event.data.get("summary")
            row.error = event.data.get("error")
            row.raw_record_refs = event.data.get("raw_record_refs") or []
            row.updated_at = datetime.now(UTC)
            row.save(
                using="session",
                update_fields=["status", "result", "error", "raw_record_refs", "updated_at"],
            )
            ReceiveEvent(self._events).execute(
                EventInput(
                    research_task_id=row.task_id,
                    actor_kind="teammate",
                    actor_id=row.actor_id,
                    type=f"teammate.{status}",
                    correlation_id=row.run_id or str(row.id),
                    causal_id=event.id,
                    event_id=f"teammate-terminal:{row.id}",
                    payload={
                        "operation_id": str(row.id),
                        "tool_call_id": row.tool_call_id,
                        "tool_name": "create_teammate",
                        "run_id": row.run_id,
                        "output": {
                            "teammate": {
                                "id": str(row.id),
                                "actor_id": row.actor_id,
                                "status": row.status,
                                "result": row.result,
                                "raw_record_refs": row.raw_record_refs,
                            }
                        },
                        "error": row.error,
                        "teammate_id": str(row.id),
                    },
                )
            )
            return True

    def _project_team_task(self, event) -> None:
        teammate_id = event.data.get("teammate_id") or ActorKind.teammate_id_from_actor_id(
            str(event.data.get("actor_id", ""))
        )
        try:
            row = TeammateRow.objects.using("session").get(
                id=UUID(str(teammate_id)), task_id=event.session_id
            )
        except (TeammateRow.DoesNotExist, ValueError):
            return
        if row.actor_id != event.data.get("actor_id") or row.run_id != event.data.get("run_id"):
            return
        self._team_task(event, row)

    def _team_task(self, event, row) -> None:
        with transaction.atomic(using="session"):
            self._update_team_task(event, row)

    def _update_team_task(self, event, row) -> None:
        task_id = event.data.get("team_task_id")
        if not task_id:
            return
        task = (
            TeamTask.objects.using("session")
            .select_for_update()
            .filter(
                id=task_id,
                research_task_id=row.task_id,
                assignee_actor_id=row.actor_id,
            )
            .first()
        )
        if task is None:
            return
        if event.type == "session.status" and event.data.get("status") == "waiting":
            status, result = "blocked", "waiting for an asynchronous operation or teammate message"
        elif event.type == "session.status" and event.data.get("status") == "running":
            status, result = "executing", None
        elif event.type == "run.completed":
            status = {"completed": "completed", "error": "failed", "cancelled": "cancelled"}.get(
                event.data.get("status")
            )
            result = event.data.get("summary")
        else:
            return
        if (
            status is None
            or task.status == status
            or task.status in {"completed", "failed", "cancelled"}
        ):
            return
        try:
            UpdateBoardTask(DjangoTeamBoardRepository()).execute(
                CollaborationScope(row.tenant_id, row.user_id, row.task_id, row.role),
                CollaborationActor(ActorKind.TEAMMATE, row.actor_id),
                task.id,
                UpdateTeamTaskInput(expected_version=task.version, status=status, result=result),
            )
        except Exception as exc:
            if not isinstance(exc, CollaborationError):
                raise

    def _record_fact(self, event) -> None:
        ReceiveEvent(self._events).execute(
            EventInput(
                research_task_id=event.session_id,
                actor_kind=event.data.get("actor_kind", "main_assistant"),
                actor_id=event.data.get("actor_id", "main"),
                type=f"runtime.{event.type.value}",
                correlation_id=event.data.get("run_id", event.id),
                causal_id=event.data.get("run_id"),
                event_id=event.id,
                payload=event.data,
            )
        )
