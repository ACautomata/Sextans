from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from adapter.db.event_repository import DjangoEventRepository
from adapter.db.session.models import Session as SessionRow
from application.events.model import EventInput
from application.events.use_case import ReceiveEvent


class TestEventInbox:
    @pytest.mark.django_db(databases=["default", "session"])
    def test_external_input_is_received_once_with_monotonic_task_sequence(self) -> None:
        task_id = uuid4()
        SessionRow.objects.using("session").create(
            id=task_id,
            tenant_id=uuid4(),
            user_id=uuid4(),
            kind="research_task",
            status="active",
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
        repository = DjangoEventRepository()
        use_case = ReceiveEvent(repository)
        correlation_id = str(uuid4())
        later = EventInput(
            research_task_id=task_id,
            actor_kind="mcp",
            actor_id="properties",
            type="mcp.operation.completed",
            payload={"operation_id": "op-1"},
            correlation_id=correlation_id,
            occurred_at=datetime(2026, 1, 2, tzinfo=UTC),
        )
        earlier = EventInput(
            research_task_id=task_id,
            actor_kind="user",
            actor_id="member-1",
            type="user.message.received",
            payload={"content": "继续"},
            correlation_id=correlation_id,
            occurred_at=later.occurred_at - timedelta(hours=5),
        )

        first = use_case.execute(later)
        duplicate = use_case.execute(later)
        second = use_case.execute(earlier)

        assert first.event.sequence == 1
        assert duplicate.event == first.event
        assert duplicate.duplicate is True
        assert second.event.sequence == 2
        assert second.event.occurred_at < first.event.occurred_at
        assert repository.events_for_task(task_id) == [first.event, second.event]
