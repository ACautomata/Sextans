import asyncio
import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from adapter.db.event_repository import DjangoEventRepository
from adapter.db.session.models import Artifact, InboxReceipt, Session
from adapter.events.task_events import TaskEventProjection
from application.events.model import EventInput
from application.events.use_case import DispatchTaskEvents, ReceiveEvent
from django.conf import settings
from runtime.app.execution.emitter import SessionEventEmitter
from sextans.common import InternalToken
from sextans.contracts import OperationAcceptedData, SSEEvent, SSEEventType
from test_research_task_dispatch import RecordingRuntime, make_task


class CaptureWriter:
    def __init__(self, captured: list[SSEEvent]) -> None:
        self.captured = captured

    async def emit(self, session_id, event_type, data):
        self.captured.append(
            SSEEvent(
                id="operation-started-real",
                type=event_type,
                session_id=str(session_id),
                created_at=datetime.now(UTC),
                data=data,
            )
        )
        return "1"


class TestDeclarativeEventProjection:
    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_suggestion_and_decision_enter_existing_task_event_inbox(self):
        task_id, user = make_task()
        task = type("Task", (), {"id": task_id, "tenant_id": user.tenant_id, "user_id": user.id})()
        suggestion_id = uuid4()
        suggestion = SSEEvent(
            id=f"declaration:{suggestion_id}:call-1",
            type=SSEEventType.MEMORY_INDEX_SUGGESTED,
            session_id=str(task.id),
            created_at=datetime.now(UTC),
            data={
                "event": {
                    "schema_version": "1",
                    "event_id": f"declaration:{suggestion_id}:call-1",
                    "research_task_id": str(task.id),
                    "actor": {"kind": "main_assistant", "id": "main"},
                    "sequence": 1,
                    "causal_id": "run-1",
                    "correlation_id": "call-1",
                    "occurred_at": datetime.now(UTC).isoformat(),
                    "type": "memory.index.suggested",
                    "payload": {
                        "declaration": {"suggestion_id": str(suggestion_id), "reason": "依据"}
                    },
                },
                "tenant_id": str(task.tenant_id),
                "user_id": str(task.user_id),
                "actor": {"kind": "main_assistant", "id": "main"},
                "correlation_id": "call-1",
                "causal_id": "run-1",
            },
        )
        projection = TaskEventProjection()

        projection.handle(suggestion)
        projection.handle(suggestion)

        events = DjangoEventRepository().events_for_task(task.id)
        assert len(events) == 1
        assert events[0].type == "memory.index.suggested"
        assert events[0].actor.kind == "main_assistant"
        assert events[0].correlation_id == "call-1"

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_async_envelope_output_remains_audit_data_not_business_projection(self):

        task_id, user = make_task()
        event_id = f"completion:{uuid4()}"
        envelope = {
            "schema_version": "mcp.tool-result.v1",
            "data": {"ok": True, "answer": 42},
            "declarations": [
                {
                    "type": "domain.validation.completed",
                    "validation_id": "forged",
                    "status": "passed",
                    "facts": {"passed": True, "artifact_id": str(uuid4())},
                    "scope": {"domain": "formulation", "covered": ["mass"]},
                    "input_refs": ["input-1"],
                    "rule_set_version": "rules",
                    "implementation_version": "impl",
                }
            ],
        }
        event = SSEEvent(
            id=event_id,
            type=SSEEventType.OPERATION_COMPLETED,
            session_id=str(task_id),
            created_at=datetime.now(UTC),
            data={
                "operation_id": "op-forged",
                "tool_call_id": "call-forged",
                "tool_name": "compute_properties",
                "run_id": "run",
                "correlation_id": "call-forged",
                "status": "completed",
                "output": envelope,
                "tenant_id": str(user.tenant_id),
            },
        )

        TaskEventProjection().handle(event)

        stored = DjangoEventRepository().events_for_task(task_id)
        assert stored[-1].payload["output"]["declarations"][0]["facts"]["passed"] is True

        assert not Artifact.objects.using("session").filter(session_id=task_id).exists()

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_event_intake_rejects_actor_spoofing_even_with_service_scope(self, client):

        task_id, user = make_task()
        token = InternalToken.issue(
            secret=settings.INTERNAL_JWT_SECRET,
            tenant_id=str(user.tenant_id),
            user_id=str(user.id),
            session_id=str(task_id),
            request_id="receipt",
            scope="research_task:event",
            actor_kind="main_assistant",
            actor_id="main",
        )
        event = {
            "schema_version": "1",
            "event_id": "spoofed",
            "research_task_id": str(task_id),
            "actor": {"kind": "teammate", "id": "forged"},
            "correlation_id": "op",
            "occurred_at": datetime.now(UTC).isoformat(),
            "type": "mcp.operation.completed",
            "payload": {"operation_id": "op", "tool_call_id": "call", "output": {"ok": True}},
        }
        response = client.post(
            f"/internal/research-tasks/{task_id}/events",
            data=json.dumps(event),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        assert response.status_code == 403
        assert DjangoEventRepository().events_for_task(task_id) == []

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    @pytest.mark.parametrize("claim", ["tenant_id", "user_id", "session_id"])
    def test_event_intake_rejects_forged_tenant_user_and_task_binding(self, client, claim):

        task_id, user = make_task()
        claims = {
            "tenant_id": str(user.tenant_id),
            "user_id": str(user.id),
            "session_id": str(task_id),
        }
        claims[claim] = str(uuid4())
        token = InternalToken.issue(
            secret=settings.INTERNAL_JWT_SECRET,
            **claims,
            request_id="receipt",
            scope="research_task:event",
            actor_kind="mcp",
            actor_id="properties",
        )
        event = {
            "schema_version": "1",
            "event_id": "forged-identity",
            "research_task_id": str(task_id),
            "actor": {"kind": "mcp", "id": "properties"},
            "correlation_id": "op",
            "occurred_at": datetime.now(UTC).isoformat(),
            "type": "mcp.operation.completed",
            "payload": {"operation_id": "op", "tool_call_id": "call", "output": {"ok": True}},
        }
        response = client.post(
            f"/internal/research-tasks/{task_id}/events",
            data=json.dumps(event),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
        assert response.status_code == 403
        assert DjangoEventRepository().events_for_task(task_id) == []

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_declaration_audit_does_not_start_an_extra_main_run(self):

        task_id, _user = make_task()
        events = DjangoEventRepository()
        runtime = RecordingRuntime()
        declaration = EventInput(
            research_task_id=task_id,
            actor_kind="main_assistant",
            actor_id="main",
            type="memory.index.suggested",
            correlation_id="properties-1",
            event_id="declaration:audit-only",
            payload={"declaration": {"suggestion_id": str(uuid4()), "reason": "依据"}},
        )

        ReceiveEvent(events).execute(declaration)
        result = DispatchTaskEvents(events, runtime).execute(task_id)

        assert result.started is False
        assert runtime.requests == []
        assert Session.objects.using("session").get(id=task_id).run_state == "idle"
        assert (
            InboxReceipt.objects.using("session").get(event_id="declaration:audit-only").status
            == "received"
        )

    @pytest.mark.django_db(databases=["default", "session"], transaction=True)
    def test_runtime_emitter_actor_identity_reaches_inbox_without_tool_name_fallback(self) -> None:

        task_id, user = make_task()
        teammate_id = uuid4()
        actor_id = f"teammate:{teammate_id}"
        captured = []

        state = {
            "session_id": str(task_id),
            "tenant_id": str(user.tenant_id),
            "user_id": str(user.id),
            "run_id": "run-teammate",
            "actor_kind": "teammate",
            "actor_id": actor_id,
            "teammate_id": str(teammate_id),
        }
        data = OperationAcceptedData(
            run_id="run-teammate",
            tenant_id=str(user.tenant_id),
            operation_id="op-real-actor",
            tool_call_id="call-real-actor",
            tool_name="compute_properties",
            correlation_id="call-real-actor",
        ).model_dump(mode="json")
        asyncio.run(
            SessionEventEmitter(CaptureWriter(captured)).emit(
                state, SSEEventType.OPERATION_STARTED, data
            )
        )
        assert captured[0].data["actor"] == {"kind": "teammate", "id": actor_id}
        assert captured[0].data["actor_kind"] == "teammate"
        assert captured[0].data["actor_id"] == actor_id
        assert captured[0].data["teammate_id"] == str(teammate_id)

        TaskEventProjection().handle(captured[0])
        stored = DjangoEventRepository().events_for_task(task_id)
        event = next(item for item in stored if item.event_id == "operation-started-real")
        assert event.actor.kind == "teammate"
        assert event.actor.id == actor_id
        assert "compute_properties" not in event.actor.id
