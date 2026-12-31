import jwt
from django.conf import settings
from django.db import transaction
from drf_spectacular.utils import extend_schema
from pydantic import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView
from sextans.common import InternalToken
from sextans.contracts import ValidationReport
from sextans.contracts.goals import GOAL_TOOLS, GoalBlock, GoalCompletion, GoalProgress

from adapter.db.goal_safety import GoalSafety
from adapter.db.identity.models import User
from adapter.db.session.models import (
    Artifact,
    Goal,
    ReviewConfirmation,
    Session,
    TaskEventOutbox,
    ToolCall,
)


class GoalCommandsView(APIView):
    anonymous_allowed = True
    authentication_classes = ()
    permission_classes = ()

    @staticmethod
    def reject(message):
        return Response({"ok": False, "error": {"code": "GOAL_REJECTED", "message": message}})

    @extend_schema(exclude=True)
    @transaction.atomic(using="session")
    def post(self, request, task_id):
        try:
            claims = InternalToken.verify(
                request.headers.get("Authorization", "").removeprefix("Bearer "),
                secret=settings.INTERNAL_JWT_SECRET,
                required_scope="runtime:goal",
            )
        except jwt.InvalidTokenError:
            return Response(status=403)
        if (
            claims.get("actor_kind") != "main_assistant"
            or claims.get("actor_id") != "main"
            or claims.get("session_id") != str(task_id)
        ):
            return Response(status=403)
        task = (
            Session.objects.select_for_update()
            .filter(
                id=task_id,
                kind="research_task",
                tenant_id=claims["tenant_id"],
                user_id=claims["user_id"],
                status="active",
            )
            .first()
        )
        if (
            not task
            or not User.objects.filter(
                pk=task.user_id,
                tenant_id=task.tenant_id,
                is_active=True,
                role__in=["admin", "member"],
            ).exists()
        ):
            return Response(status=403)
        scope = {"session_id": task.id, "tenant_id": task.tenant_id}
        run = task.active_run_id
        if task.run_state != "running" or not run or run != claims["request_id"]:
            return self.reject("主运行已失效")
        goal = Goal.objects.select_for_update().filter(**scope, status="running").first()
        data = request.data
        outbox = TaskEventOutbox.objects.filter(
            task_id=task.id, idempotency_key=f"main-run:{run}"
        ).first()
        bound = outbox.payload["request"].get("goal") if outbox else None
        if (
            not goal
            or not bound
            or data.get("id") != str(goal.id)
            or data.get("revision") != goal.revision
            or bound["id"] != str(goal.id)
            or bound.get("generation", 0) != goal.generation
            or bound["revision"] != goal.revision
        ):
            return self.reject("目标或修订已失效，请重新读取")
        schema = GOAL_TOOLS.get(data.get("tool"))
        if not schema:
            return self.reject("未知目标操作")
        try:
            command = schema.model_validate(data.get("args"))
        except ValidationError as exc:
            return self.reject(str(exc))
        if isinstance(command, GoalProgress):
            if command.tool_call_ids:
                refs = set(command.tool_call_ids)
                calls = ToolCall.objects.filter(
                    **scope, tool_call_id__in=refs, status="success"
                ).exclude(tool_name__in=GOAL_TOOLS).exclude(output__isnull=True)
                if calls.count() != len(refs):
                    return self.reject("请引用本任务中成功的查询")
                GoalSafety.record_conclusion(goal, run, command.progress)
            if command.progress not in goal.progress:
                goal.progress.append(command.progress)
                goal.save(update_fields=["progress", "updated_at"])
        elif isinstance(command, (GoalBlock, GoalCompletion)):
            if isinstance(command, GoalCompletion):
                problem = self.validate_evidence(task, scope, command)
                if problem:
                    return self.reject(problem)
                goal.status = "completed"
            else:
                goal.status = "blocked"
            goal.report = command.model_dump(mode="json")
            goal.save(update_fields=["report", "status", "updated_at"])
        return Response({"ok": True, "status": goal.status})

    @staticmethod
    def validate_evidence(task, scope, command):
        if (
            task.waiting_for
            or ReviewConfirmation.objects.filter(
                **scope, status__in=["pending", "decided"]
            ).exists()
        ):
            return "仍有待处理的结果或人工确认"
        artifacts = Artifact.objects.filter(**scope)
        refs = {ref for item in command.requirements for ref in item.artifact_ids}
        if artifacts.filter(
            id__in=refs,
            status="approved",
            validation_state="verified",
            validation_report__isnull=False,
        ).count() != len(refs):
            return "请引用本任务中已核验且人工批准的产物"
        for artifact in artifacts.filter(id__in=refs):
            try:
                report = ValidationReport.model_validate(artifact.validation_report)
            except ValidationError:
                return "产物核验记录无效"
            if (
                not report.passed
                or report.artifact_id != str(artifact.id)
                or report.domain != artifact.artifact_type
                or not report.binds_payload(artifact.payload)
            ):
                return "产物已更改，请重新核验"
        if artifacts.filter(supersedes_artifact_id__in=refs).exists():
            return "引用的产物已被新版本替代"
        calls = {ref for item in command.requirements for ref in item.tool_call_ids}
        if ToolCall.objects.filter(
            **scope, tool_call_id__in=calls, status="success"
        ).count() != len(calls):
            return "请引用本任务中成功的工具调用"
        return None
