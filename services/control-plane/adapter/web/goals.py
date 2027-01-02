import math
from uuid import UUID

from application import clock
from application.collaboration.use_case import RetireGoalTeammates
from application.events.model import EventInput
from application.session.access import SessionAccessGuard
from application.session.model import SessionNotFound, SessionNotWritable
from django.db import transaction
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from sextans.contracts import RuntimeCancelRequest

from adapter.db.collaboration_repository import DjangoTeammateRepository
from adapter.db.event_repository import DjangoEventRepository
from adapter.db.repositories import DjangoSessionRepository
from adapter.db.session.models import GOAL_TERMINAL, Goal, GoalCall, Session, Teammate
from adapter.runtime.client import HttpAgentRuntimeGateway
from adapter.web.audit import RequestAudit


class RequirementSerializer(serializers.Serializer):
    requirement = serializers.CharField()
    satisfied = serializers.BooleanField()
    evidence = serializers.CharField()
    limitations = serializers.CharField()
    artifact_ids = serializers.ListField(child=serializers.UUIDField())
    tool_call_ids = serializers.ListField(child=serializers.CharField())


class GoalReportSerializer(serializers.Serializer):
    summary = serializers.CharField(required=False)
    requirements = RequirementSerializer(many=True, required=False)
    attempts = serializers.CharField(required=False)
    partial_results = serializers.CharField(required=False)
    supplement = serializers.CharField(required=False)
    missing = serializers.CharField(required=False)


class GoalSerializer(serializers.Serializer):
    used = serializers.IntegerField(required=False)
    budget = serializers.IntegerField(required=False, allow_null=True)
    usage_unresolved = serializers.BooleanField(required=False)
    notice = serializers.CharField(required=False)
    retry_in_seconds = serializers.SerializerMethodField()
    retry_attempt = serializers.SerializerMethodField()
    waiting_for = serializers.SerializerMethodField()

    @staticmethod
    def retry_deadline(goal) -> float | None:
        if goal.status != "running":
            return None
        retry_at = goal.safety.get("retry_at")
        return float(retry_at) if retry_at is not None else None

    def get_retry_in_seconds(self, goal) -> int | None:
        deadline = self.retry_deadline(goal)
        if deadline is None:
            return None
        return max(0, math.ceil(deadline - clock.CLOCK.timestamp()))

    def get_retry_attempt(self, goal) -> int | None:
        if self.retry_deadline(goal) is None:
            return None
        return goal.safety.get("retries")

    def get_waiting_for(self, goal) -> list[str]:
        if goal.status not in {"waiting", "paused"}:
            return []
        session = goal.session
        waits = ["人工确认"] if session.run_state == "interrupted" else []
        pending = DjangoEventRepository.outstanding_operations(session)
        if not pending:
            return waits
        names = {
            str(pk): name for pk, name in Teammate.objects.filter(
                task=session, tenant_id=goal.tenant_id
            ).values_list("pk", "name")
        }
        for operation in pending:
            waits.append(
                f"协作者 {names[operation]}" if operation in names else f"计算 {operation}"
            )
        return waits

    previous_objectives = serializers.ListField(child=serializers.CharField(), required=False)
    progress = serializers.ListField(child=serializers.CharField(), required=False)
    report = GoalReportSerializer(required=False)
    id = serializers.UUIDField()
    objective = serializers.CharField()
    revision = serializers.IntegerField()
    status = serializers.CharField()
    created_at = serializers.DateTimeField()
    updated_at = serializers.DateTimeField()


class GoalEnvelopeSerializer(serializers.Serializer):
    goal = GoalSerializer()


class GoalsEnvelopeSerializer(serializers.Serializer):
    goals = GoalSerializer(many=True)


class CreateGoalSerializer(serializers.Serializer):
    budget = serializers.IntegerField(required=False, min_value=1, max_value=10**12)
    objective = serializers.CharField(max_length=10000)
    request_id = serializers.UUIDField()


class GoalsView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(responses=GoalsEnvelopeSerializer)
    def get(self, request, session_id: UUID):
        goals = GoalAccess(request).read(session_id)
        return Response({"goals": GoalSerializer(goals.order_by("-created_at"), many=True).data})

    @extend_schema(
        request=CreateGoalSerializer,
        responses={200: GoalEnvelopeSerializer, 201: GoalEnvelopeSerializer},
    )
    @transaction.atomic(using="session")
    def post(self, request, session_id: UUID):
        session = GoalAccess(request).lock(session_id)
        return self.create(session, request.data)

    @staticmethod
    def create(session, data, *, announce=True):
        payload = CreateGoalSerializer(data=data)
        payload.is_valid(raise_exception=True)
        goals = Goal.objects.filter(tenant_id=session.tenant_id, session_id=session.id)
        data = payload.validated_data
        previous = goals.filter(request_id=data["request_id"]).first()
        if previous:
            original = (previous.previous_objectives or [previous.objective])[0]
            if original != data["objective"]:
                raise SessionNotWritable("同一请求不能修改目标")
            return Response({"goal": GoalSerializer(previous).data})
        if goals.exclude(status__in=GOAL_TERMINAL).exists():
            raise SessionNotWritable("请先结束当前自主目标")
        goal = Goal.objects.create(tenant_id=session.tenant_id, session_id=session.id, **data)
        GoalControl.start(session, goal, f"goal-start:{goal.id}")
        DjangoEventRepository.goal_changed(goal, "已设置自主目标。" if announce else None)
        return Response({"goal": GoalSerializer(goal).data}, status=201)


class GoalAccess:
    def __init__(self, request):
        self.user = request.user
        self.guard = SessionAccessGuard(
            DjangoSessionRepository(), audit=RequestAudit.recorder_of(request)
        )

    def read(self, session_id):
        self.guard.load(self.user, session_id)
        return Goal.objects.filter(tenant_id=self.user.tenant_id, session_id=session_id)

    def lock(self, session_id):
        Session.objects.select_for_update().filter(
            tenant_id=self.user.tenant_id, pk=session_id
        ).first()
        session = self.guard.load(self.user, session_id)
        self.guard.require_write(self.user, session)
        session.require_writable()
        return session


class GoalControlSerializer(serializers.Serializer):
    budget = serializers.IntegerField(required=False, min_value=1, max_value=10**12)
    supplement = serializers.CharField(required=False, max_length=10000)


class GoalControlView(APIView):
    action = ""
    permission_classes = [IsAuthenticated]

    @extend_schema(request=GoalControlSerializer, responses=GoalEnvelopeSerializer)
    @transaction.atomic(using="session")
    def post(self, request, session_id: UUID, goal_id: UUID):
        session = GoalAccess(request).lock(session_id)
        goal = (
            Goal.objects.select_for_update()
            .filter(tenant_id=session.tenant_id, session_id=session.id, pk=goal_id)
            .first()
        )
        if goal is None:
            raise SessionNotFound(str(goal_id))
        GoalControl(self.action).apply(session, goal, request.data, request.request_id)
        return Response({"goal": GoalSerializer(goal).data})


class GoalControl:
    def __init__(self, action, *, announce=True):
        self.action = action
        self.announce = announce

    @staticmethod
    def start(session, goal, key):
        DjangoEventRepository().receive(
            EventInput(
                research_task_id=session.id, actor_kind="user", actor_id=str(session.user_id),
                type="goal.started", event_id=key, correlation_id=str(goal.id),
                payload={"goal_id": str(goal.id), "generation": goal.generation},
            )
        )

    def apply(self, session, goal, data, request_id):
        if self.action in {"budget", "resume"} and goal.usage_unresolved:
            raise SessionNotWritable(GoalCall.UNMETERED)
        if self.action == "revise":
            goal.previous_objectives.append(goal.objective)
            goal.objective = data["objective"]
            goal.revision += 1
            goal.safety = {"notice": goal.notice} if GoalCall.unresolved(goal) else {}
            goal.save(update_fields=[
                "safety", "objective", "previous_objectives", "revision", "updated_at"
            ])
            DjangoEventRepository.goal_changed(goal)
            if goal.status == "running":
                self.start(session, goal, f"goal-revision:{goal.id}:{goal.revision}")
            return
        if self.action == "budget":
            payload = GoalControlSerializer(data=data)
            payload.is_valid(raise_exception=True)
            limit = payload.validated_data.get("budget")
            if goal.status in GOAL_TERMINAL or not limit or limit < (goal.budget or 0):
                raise SessionNotWritable("只能提高未结束目标的额度")
            if limit != goal.budget:
                goal.budget = limit
                goal.save(update_fields=["budget", "updated_at"])
                DjangoEventRepository.check_missing_usage(goal)
                if goal.used >= limit and goal.status in {"running", "waiting"}:
                    DjangoEventRepository.halt_goal(goal, "paused")
        elif self.action == "resume":
            if goal.budget and goal.used >= goal.budget:
                raise SessionNotWritable("请先追加额度")
            if goal.status in GOAL_TERMINAL:
                raise SessionNotWritable("已结束的目标无法恢复")
            if goal.status == "blocked":
                payload = GoalControlSerializer(data=data)
                payload.is_valid(raise_exception=True)
                supplement = payload.validated_data.get("supplement")
                if not supplement:
                    raise SessionNotWritable("请先补足缺失条件")
                goal.report["supplement"] = supplement
                goal.generation += 1
            if goal.status in {"blocked", "paused"}:
                waiting = session.waiting_for or session.run_state == "interrupted"
                goal.status = "waiting" if waiting else "running"
                goal.safety = {"seen": goal.safety.get("seen", [])}
                goal.save(update_fields=["status", "report", "generation", "safety", "updated_at"])
                notice = "自主目标仍在等待。" if waiting else "自主目标已恢复。"
                DjangoEventRepository.goal_changed(goal, notice if self.announce else None)
                if not waiting:
                    self.start(session, goal, f"goal-resume:{goal.id}:{goal.generation}")
        elif goal.status not in GOAL_TERMINAL and (
            self.action == "cancel" or goal.status in {"running", "waiting"}
        ):
            events = DjangoEventRepository()
            run = session.active_run_id
            row = events.outbox_for_run(run) if run else None
            bound = row.payload["request"].get("goal") if row else None
            if (
                bound and bound["id"] == str(goal.id)
                and bound.get("generation", 0) == goal.generation
                and bound["status"] == "running"
                and session.run_state == "running"
            ):
                cancellation = RuntimeCancelRequest(
                    session_id=session.id, tenant_id=session.tenant_id, user_id=session.user_id,
                    run_id=run, request_id=request_id,
                )
                transaction.on_commit(
                    lambda: HttpAgentRuntimeGateway().cancel(cancellation),
                    using="session", robust=True,
                )
            events.halt_goal(
                goal, "cancelled" if self.action == "cancel" else "paused", announce=self.announce
            )
            RetireGoalTeammates(DjangoTeammateRepository()).execute(goal, clock.CLOCK.now())
            if goal.status == "cancelled" and session.waiting_for:
                Session.objects.filter(pk=session.id).update(waiting_for=[])
                Session.objects.filter(pk=session.id, run_state="waiting").update(run_state="idle")
