from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from sextans.contracts import EventActor, EventEnvelope


class TestTaskEventContracts:
    def test_event_envelope_preserves_task_identity_order_causality_and_schema(self) -> None:
        task_id = uuid4()
        cause_id = str(uuid4())
        correlation_id = str(uuid4())
        event = EventEnvelope(
            event_id=str(uuid4()),
            research_task_id=task_id,
            actor=EventActor(kind="user", id="user-7"),
            sequence=42,
            causal_id=cause_id,
            correlation_id=correlation_id,
            occurred_at=datetime(2026, 1, 2, tzinfo=UTC),
            type="mcp.operation.completed",
            payload={"operation_id": "operation-9", "result": {"value": 3}},
        )

        restored = EventEnvelope.model_validate_json(event.model_dump_json())

        assert restored == event
        assert restored.schema_version == "1"
        assert restored.research_task_id == task_id
        assert restored.actor.kind == "user"
        assert restored.actor.id == "user-7"
        assert restored.sequence == 42
        assert restored.causal_id == cause_id
        assert restored.correlation_id == correlation_id
