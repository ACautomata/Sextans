import jwt
from django.conf import settings
from django.db import transaction
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.response import Response
from rest_framework.views import APIView
from sextans.common import InternalToken

from adapter.db.event_repository import DjangoEventRepository
from adapter.db.session.models import (
    Goal,
    GoalCall,
    InboxReceipt,
    Session,
    TaskEventOutbox,
    Teammate,
)


class GoalMeterSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    for_model = serializers.BooleanField(required=False)
    call_id = serializers.UUIDField(required=False)
    tokens = serializers.IntegerField(
        required=False, allow_null=True, min_value=0, max_value=10**12
    )


class GoalBudgetView(APIView):
    anonymous_allowed = True
    authentication_classes = ()
    permission_classes = ()

    @extend_schema(exclude=True)
    @transaction.atomic(using="session")
    def post(self, request, task_id):
        try:
            claims = InternalToken.verify(
                request.headers.get("Authorization", "").removeprefix("Bearer "),
                secret=settings.INTERNAL_JWT_SECRET,
                required_scope="runtime:goal-budget",
            )
        except jwt.InvalidTokenError:
            return Response(status=403)
        if claims.get("session_id") != str(task_id):
            return Response(status=403)
        payload = GoalMeterSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        data = payload.validated_data
        task = (
            Session.objects.select_for_update()
            .filter(
                pk=task_id,
                tenant_id=claims["tenant_id"],
                user_id=claims["user_id"],
            )
            .first()
        )
        goal = (
            Goal.objects.select_for_update()
            .filter(
                session=task,
                tenant_id=claims["tenant_id"],
                pk=data["id"],
            )
            .first()
        )
        if not task or not goal:
            return Response(status=403)
        run = claims["request_id"]
        actor = claims["actor_id"]
        identity = dict(goal=goal, run_id=run, actor_id=actor, call_id=data.get("call_id"))
        if "tokens" in data:
            # An admitted call can settle after pause, cancellation or replacement.
            call = GoalCall.objects.filter(**identity).first()
            if not call:
                return Response(status=403)
            if call.tokens is None and data["tokens"] is None:
                call.missing_usage = True
                call.save(update_fields=["missing_usage"])
                DjangoEventRepository.pause_unmetered(goal)
                return Response({"used": goal.used})
            if call.tokens is None:
                call.tokens = data["tokens"]
                call.missing_usage = False
                call.save(update_fields=["tokens", "missing_usage"])
                if goal.notice == GoalCall.UNMETERED and not GoalCall.unresolved(goal):
                    goal.safety.pop("notice")
                    goal.save(update_fields=["safety"])
                goal.used += call.tokens
                goal.save(update_fields=["used", "updated_at"])
                if (
                    goal.budget
                    and goal.used >= goal.budget
                    and goal.status in {"running", "waiting"}
                ):
                    DjangoEventRepository.pause_for_budget(goal)
                else:
                    DjangoEventRepository.goal_changed(goal)
            return Response({"used": goal.used})
        DjangoEventRepository.check_missing_usage(goal)
        if task.status != "active":
            return Response(status=409)
        if claims["actor_kind"] == "main_assistant" and actor == "main":
            row = TaskEventOutbox.objects.filter(
                task=task, idempotency_key=f"main-run:{run}"
            ).first()
            bound = row.payload["request"].get("goal") if row else None
            if (
                task.active_run_id != run
                or task.run_state != "running"
                or not bound
                or bound["status"] != "running"
                or bound["id"] != str(goal.id)
            ):
                return Response(status=409)
            if (
                goal.status == "paused" and goal.safety.get("budget_pause")
                and bound["generation"] + 1 == goal.generation
                and row.payload["request"].get("message")
                and not row.payload["request"].get("resume")
                and InboxReceipt.objects.filter(
                    task=task, claim_token=run, status="processed",
                    event__event_type="user.message.received", event__actor_kind="user",
                ).exists()
            ):
                return Response(status=409, headers={"X-Goal-Stop": "answer-only"})
            if bound["generation"] != goal.generation or goal.status != "running":
                return Response(status=409)
        elif goal.status not in {"running", "waiting"}:
            return Response(status=409)
        elif (
            claims["actor_kind"] != "teammate"
            or not Teammate.objects.filter(
                goal_id=goal.id,
                task=task,
                actor_id=actor,
                run_id=run,
                status="executing",
            ).exists()
        ):
            return Response(status=403)
        if "call_id" not in data:
            if (
                claims["actor_kind"] == "main_assistant"
                and data.get("for_model")
                and row.payload.get("model_revision", bound["revision"]) != goal.revision
            ):
                # A tool read alone must never authorize a decision from an older prompt.
                row.payload["model_revision"] = goal.revision
                row.save(update_fields=["payload"])
            return Response(Goal.current_data(task.tenant_id, task.id))
        if GoalCall.objects.filter(goal=goal, call_id=data["call_id"]).exists():
            return Response(status=409)
        GoalCall.objects.create(**identity)
        return Response({"used": goal.used, "budget": goal.budget})
