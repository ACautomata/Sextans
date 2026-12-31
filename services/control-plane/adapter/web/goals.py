from uuid import UUID

from application.events.model import EventInput
from application.session.access import SessionAccessGuard
from application.session.model import SessionNotFound, SessionNotWritable
from django.db import transaction
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from adapter.db.event_repository import DjangoEventRepository
from adapter.db.repositories import DjangoSessionRepository
from adapter.db.session.models import GOAL_TERMINAL, Goal, Session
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
    missing = serializers.CharField(required=False)


class GoalSerializer(serializers.Serializer):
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
        payload = CreateGoalSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        goals = Goal.objects.filter(tenant_id=session.tenant_id, session_id=session.id)
        data = payload.validated_data
        previous = goals.filter(request_id=data["request_id"]).first()
        if previous:
            if previous.objective != data["objective"]:
                raise SessionNotWritable("同一请求不能修改目标")
            return Response({"goal": GoalSerializer(previous).data})
        if goals.exclude(status__in=GOAL_TERMINAL).exists():
            raise SessionNotWritable("请先结束当前自主目标")
        goal = Goal.objects.create(tenant_id=session.tenant_id, session_id=session.id, **data)
        DjangoEventRepository().receive(
            EventInput(
                research_task_id=session.id,
                actor_kind="user",
                actor_id=str(session.user_id),
                type="goal.started",
                event_id=f"goal-start:{goal.id}",
                correlation_id=str(goal.id),
                payload={"goal_id": str(goal.id)},
            )
        )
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


class CancelGoalView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(request=None, responses=GoalEnvelopeSerializer)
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
        if goal.status not in GOAL_TERMINAL:
            goal.status = "cancelled"
            goal.save(update_fields=["status", "updated_at"])
        return Response({"goal": GoalSerializer(goal).data})
