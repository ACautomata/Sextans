from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from application.collaboration.board import TeamTask
from application.collaboration.model import (
    CollaborationActor,
    CollaborationConflict,
    CollaborationForbidden,
)
from application.events.model import EventInput
from application.events.use_case import ReceiveEvent
from django.db import transaction
from django.db.models import Q
from sextans.common import Uuid7
from sextans.contracts import (
    ActorKind,
    CreateTeamTaskInput,
    TeamTaskView,
    UpdateTeamTaskInput,
)

from adapter.db.archive.models import RawArchiveRecord
from adapter.db.event_repository import DjangoEventRepository
from adapter.db.session.models import Artifact, Session, TaskEventOutbox, Teammate, ToolCall
from adapter.db.session.models import TeamTask as TeamTaskRow
from adapter.events.team_stream import TeamStreamPublisher


class DjangoTeamBoardRepository:
    @staticmethod
    def _view(row: TeamTaskRow) -> TeamTaskView:
        return TeamTaskView(
            id=row.id,
            research_task_id=row.research_task_id,
            parent_task_id=row.parent_task_id,
            title=row.title,
            detail=row.detail,
            requires_numerical=row.requires_numerical,
            creator_actor_id=row.creator_actor_id,
            assignee_actor_id=row.assignee_actor_id,
            status=row.status,
            dependencies=row.dependencies,
            result=row.result,
            blocked_reason=row.blocked_reason,
            error=row.error,
            record_refs=row.record_refs,
            version=row.version,
            created_at=row.created_at
            if isinstance(row.created_at, str)
            else row.created_at.isoformat(),
            updated_at=row.updated_at
            if isinstance(row.updated_at, str)
            else row.updated_at.isoformat(),
        )

    @staticmethod
    def _locked_task(scope):
        task = Session.objects.using("session").select_for_update().get(id=scope.research_task_id)
        if task.tenant_id != scope.tenant_id or task.user_id != scope.user_id:
            raise CollaborationForbidden("research task scope mismatch")
        return task

    @classmethod
    def _record_refs(cls, scope, row, references: list[str]) -> None:
        for reference in references:
            if cls._raw_ref_allowed(scope, reference):
                continue
            if row.requires_numerical and cls._numerical_ref_allowed(scope, reference):
                continue
            raise CollaborationForbidden(
                "record reference is outside the authorized research task"
            )

    @staticmethod
    def _raw_ref_allowed(scope, reference: str) -> bool:
        try:
            record_id = UUID(reference.removeprefix("raw:"))
        except ValueError:
            return False
        return (
            RawArchiveRecord.objects.using("session")
            .filter(
                id=record_id,
                tenant_id=scope.tenant_id,
                session_id=scope.research_task_id,
                complete=True,
            )
            .exists()
        )

    @staticmethod
    def _numerical_ref_allowed(scope, reference: str) -> bool:
        confirmed_solve = (
            ToolCall.objects.using("session")
            .filter(
                tenant_id=scope.tenant_id,
                session_id=scope.research_task_id,
                tool_name="solve_model",
                mcp_server="numerics",
                status="success",
                output__run_status="succeeded",
            )
            .exclude(output__contains={"pending": True})
            .exclude(review_result__isnull=True)
            .exclude(review_result="")
            .exclude(review_result="deny")
            .filter(Q(tool_call_id=reference) | Q(output__run_id=reference))
            .exists()
        )
        if confirmed_solve:
            return True
        try:
            report_id = UUID(reference)
        except ValueError:
            return False
        return (
            Artifact.objects.using("session")
            .filter(
                id=report_id,
                tenant_id=scope.tenant_id,
                artifact_type="experiment_planning_report",
                validation_state="verified",
            )
            .exists()
        )

    def _assignee(self, task, actor_id: str) -> None:
        if actor_id == "main":
            return
        teammate = (
            Teammate.objects.using("session")
            .filter(
                task_id=task.id,
                actor_id=actor_id,
                tenant_id=task.tenant_id,
            )
            .exclude(status="cancelled")
            .first()
        )
        if teammate is None:
            raise CollaborationForbidden(
                "assignee must be the main assistant or an active teammate"
            )

    def create(self, scope, actor: CollaborationActor, request: CreateTeamTaskInput) -> TeamTask:
        with transaction.atomic(using="session"):
            task = self._locked_task(scope)
            existing = (
                TeamTaskRow.objects.using("session")
                .filter(
                    research_task_id=task.id,
                    idempotency_key=request.idempotency_key,
                )
                .first()
            )
            if existing is not None:
                return TeamTask(self._view(existing))
            if TeamTaskRow.objects.using("session").filter(research_task_id=task.id).count() >= 200:
                raise CollaborationConflict("team task capacity is 200")
            self._assignee(task, request.assignee_actor_id)
            dependencies = list(
                TeamTaskRow.objects.using("session")
                .select_for_update()
                .filter(
                    research_task_id=task.id,
                    id__in=request.dependency_ids,
                )
            )
            if len(dependencies) != len(set(request.dependency_ids)):
                raise CollaborationForbidden("dependencies must belong to this research task")
            if request.parent_task_id is not None:
                parent = (
                    TeamTaskRow.objects.using("session")
                    .filter(
                        research_task_id=task.id,
                        id=request.parent_task_id,
                    )
                    .first()
                )
                if parent is None:
                    raise CollaborationForbidden("parent task must belong to this research task")
                if not actor.main and parent.assignee_actor_id != actor.id:
                    raise CollaborationForbidden("teammates may only extend their own task")
            domain = TeamTask.create(scope, actor.id, request)
            if all(row.status == "completed" for row in dependencies):
                domain = TeamTask(domain.view.model_copy(update={"status": "ready"}))
            view = domain.view
            row = TeamTaskRow.objects.using("session").create(
                id=view.id,
                tenant_id=scope.tenant_id,
                user_id=scope.user_id,
                research_task_id=task.id,
                parent_task_id=view.parent_task_id,
                title=view.title,
                detail=view.detail,
                requires_numerical=view.requires_numerical,
                creator_actor_id=view.creator_actor_id,
                assignee_actor_id=view.assignee_actor_id,
                status=view.status,
                dependencies=[str(item) for item in view.dependencies],
                version=view.version,
                idempotency_key=request.idempotency_key,
                tool_call_id=request.tool_call_id,
                created_at=datetime.fromisoformat(view.created_at),
                updated_at=datetime.fromisoformat(view.updated_at),
            )
            self._event(row, "team.task.created", request.tool_call_id, actor)
            if row.status == "ready":
                self._wake(row, request.tool_call_id, actor)
            return TeamTask(self._view(row))

    def dispatching(self, row: TeamTaskRow, request_id: str) -> None:
        locked = TeamTaskRow.objects.using("session").select_for_update().get(id=row.id)
        started = TeamTask(self._view(locked)).start()
        self._save(locked, started)
        actor = (
            CollaborationActor(kind=ActorKind.MAIN_ASSISTANT, id="main")
            if locked.assignee_actor_id == "main"
            else CollaborationActor(kind=ActorKind.TEAMMATE, id=locked.assignee_actor_id)
        )
        self._event(locked, "team.task.executing", request_id, actor)

    def update(self, scope, actor: CollaborationActor, task_id: UUID, request: UpdateTeamTaskInput):
        with transaction.atomic(using="session"):
            task = self._locked_task(scope)
            row = (
                TeamTaskRow.objects.using("session")
                .select_for_update()
                .filter(
                    id=task_id,
                    research_task_id=task.id,
                    tenant_id=scope.tenant_id,
                )
                .first()
            )
            if row is None:
                return None
            self._record_refs(scope, row, request.record_refs)
            domain = TeamTask(self._view(row)).update(actor, request)
            self._save(row, domain)
            if request.assignee_actor_id is not None:
                self._assignee(task, row.assignee_actor_id)
                if row.status != "blocked":
                    self._release(row, request.tool_call_id, force=True, actor=actor)
            self._event(row, "team.task.updated", request.tool_call_id, actor)
            if row.status in {"failed", "cancelled"}:
                self._block_dependents(row, request.tool_call_id, actor)
            if row.status == "completed":
                self._release_dependents(row, request.tool_call_id, actor)
            if row.status in {"completed", "failed", "cancelled", "blocked"}:
                self._completion(row, request.tool_call_id, actor)
            return TeamTask(self._view(row))

    @staticmethod
    def _save(row, domain: TeamTask) -> None:
        view = domain.view
        row.status = view.status
        row.result = view.result
        row.blocked_reason = view.blocked_reason
        row.record_refs = [str(item) for item in view.record_refs]
        row.assignee_actor_id = view.assignee_actor_id
        row.version = view.version
        row.updated_at = datetime.fromisoformat(view.updated_at)
        row.save(
            using="session",
            update_fields=[
                "status",
                "result",
                "blocked_reason",
                "record_refs",
                "assignee_actor_id",
                "version",
                "updated_at",
            ],
        )

    def _release_dependents(self, row, tool_call_id: str, actor) -> None:
        dependents = (
            TeamTaskRow.objects.using("session")
            .select_for_update()
            .filter(
                research_task_id=row.research_task_id,
                status="pending",
                dependencies__contains=[str(row.id)],
            )
        )
        for dependent in dependents:
            self._release(dependent, tool_call_id, actor=actor)

    def _release(self, row, tool_call_id: str, *, actor, force: bool = False) -> None:
        dependencies = TeamTaskRow.objects.using("session").filter(id__in=row.dependencies)
        view = self._view(row)
        if (
            force
            and view.status == "pending"
            and all(item.status == "completed" for item in dependencies)
        ):
            released = TeamTask(
                view.model_copy(update={"status": "ready", "version": view.version + 1})
            )
        else:
            released = TeamTask(view).ready([item.status for item in dependencies])
        if released.view.status == row.status:
            return
        self._save(row, released)
        self._wake(row, tool_call_id, actor)
        self._event(row, "team.task.ready", tool_call_id, actor)

    def _block_dependents(self, row, tool_call_id: str, actor) -> None:
        dependents = (
            TeamTaskRow.objects.using("session")
            .select_for_update()
            .filter(
                research_task_id=row.research_task_id,
                status="pending",
                dependencies__contains=[str(row.id)],
            )
        )
        for dependent in dependents:
            blocked = TeamTask(self._view(dependent)).block_dependents()
            self._save(dependent, blocked)
            self._event(dependent, "team.task.updated", tool_call_id, actor)
            self._completion(dependent, tool_call_id, actor)

    def _completion(self, row, tool_call_id: str, actor) -> None:
        self._event(row, f"team.task.{row.status}", tool_call_id, actor, wake=True)

    def _wake(self, row, tool_call_id: str, actor) -> None:
        if row.assignee_actor_id == "main":
            self._event(row, "team.task.ready", tool_call_id, actor, wake=True)
        else:
            self._notify_teammate(row, tool_call_id)

    @staticmethod
    def _notify_teammate(row, tool_call_id: str) -> None:
        teammate = (
            Teammate.objects.using("session")
            .filter(
                task_id=row.research_task_id,
                actor_id=row.assignee_actor_id,
            )
            .exclude(status__in=["failed", "cancelled"])
            .first()
        )
        if teammate is None:
            return
        TaskEventOutbox.objects.using("session").get_or_create(
            idempotency_key=f"teammate-run:{teammate.id}:{row.id}:{row.version}",
            defaults={
                "id": Uuid7.new(),
                "tenant_id": row.tenant_id,
                "task_id": row.research_task_id,
                "event_type": "teammate.run.requested",
                "payload": {
                    "teammate_id": str(teammate.id),
                    "team_task_id": str(row.id),
                    "run_id": str(Uuid7.new()),
                    "request_id": tool_call_id or f"team-task:{row.id}",
                },
                "created_at": datetime.now(UTC),
            },
        )

    @staticmethod
    def _event(
        row, event_type: str, tool_call_id: str, actor: CollaborationActor, wake: bool = False
    ) -> None:
        view = DjangoTeamBoardRepository._view(row)
        payload = {
            "task": view.model_dump(mode="json"),
            "task_id": str(row.id),
            "tool_call_id": tool_call_id or row.tool_call_id,
            "tool_name": "update_team_task",
        }
        if wake:
            payload.update({"operation_id": str(row.id), "output": {"task": payload["task"]}})
        received = ReceiveEvent(DjangoEventRepository()).execute(
            EventInput(
                research_task_id=row.research_task_id,
                actor_kind=actor.kind,
                actor_id=actor.id,
                type=event_type,
                correlation_id=str(row.id),
                causal_id=tool_call_id or None,
                event_id=f"team-task:{row.id}:{row.version}:{event_type}",
                payload=payload,
            )
        )
        TeamStreamPublisher.on_commit(received.event)

    def get(self, scope, task_id: UUID) -> TeamTask | None:
        row = (
            TeamTaskRow.objects.using("session")
            .filter(
                id=task_id,
                research_task_id=scope.research_task_id,
                tenant_id=scope.tenant_id,
            )
            .first()
        )
        return TeamTask(self._view(row)) if row else None

    def list(self, scope) -> list[TeamTask]:
        return [
            TeamTask(self._view(row))
            for row in TeamTaskRow.objects.using("session")
            .filter(
                research_task_id=scope.research_task_id,
                tenant_id=scope.tenant_id,
            )
            .order_by("created_at")
        ]
