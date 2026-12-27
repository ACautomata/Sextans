from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from adapter.db.handoff_repository import DjangoOutboxRepository
from adapter.db.session.models import OutboxEvent as OutboxEventRow
from adapter.events.outbox_relay import OutboxRelay
from application.handoff.model import OutboxEvent
from django.db import connections
from sextans.contracts import HandoffConfirmedEvent


class FakeRedis:
    def __init__(self, fail_first: bool = False) -> None:
        self.entries: list[tuple[str, dict]] = []
        self.fail_first = fail_first
        self.failed = False

    def xadd(self, stream: str, fields: dict) -> str:
        if self.fail_first and not self.failed:
            self.failed = True
            raise ConnectionError("redis unavailable")
        self.entries.append((stream, fields))
        return f"{len(self.entries)}-0"


class StopLoop(BaseException):
    pass


class TestOutboxRelay:
    def make_event(self) -> OutboxEvent:
        payload = HandoffConfirmedEvent(
            handoff_id=str(uuid4()),
            from_session_id=str(uuid4()),
            to_session_id=str(uuid4()),
            tenant_id=str(uuid4()),
            user_id=str(uuid4()),
            stage="formulation",
            prompt="下游任务说明",
            payload={"candidates": []},
            artifact_refs=[],
            suggested_skills=["formulation_screening"],
        )
        return OutboxEvent.create(
            tenant_id=uuid4(),
            aggregate_type="handoff",
            aggregate_id=uuid4(),
            event_type="handoff.confirmed",
            payload=payload.model_dump(mode="json"),
            now=datetime.now(UTC),
        )

    @pytest.mark.django_db(databases=["default", "session"])
    def test_relay_publishes_pending_events_once_to_redis_stream(self) -> None:
        outbox = DjangoOutboxRepository()
        event = outbox.add(self.make_event())
        redis = FakeRedis()
        relay = OutboxRelay(outbox=outbox, client=redis, stream="handoff:events")

        assert relay.poll_once() == 1
        assert len(redis.entries) == 1
        stream, fields = redis.entries[0]
        assert stream == "handoff:events"
        assert fields["event_id"] == str(event.id)
        assert fields["event_type"] == "handoff.confirmed"
        parsed = HandoffConfirmedEvent.model_validate_json(fields["event"])
        assert parsed.prompt == "下游任务说明"
        assert parsed.suggested_skills == ["formulation_screening"]

        row = OutboxEventRow.objects.using("session").get(id=event.id)
        assert row.status == "published"
        assert row.published_at is not None
        assert row.attempts == 1

        # Already published events are not republished.
        assert relay.poll_once() == 0
        assert len(redis.entries) == 1

    @pytest.mark.django_db(databases=["default", "session"])
    def test_relay_keeps_event_pending_on_publish_failure_and_retries(self) -> None:
        outbox = DjangoOutboxRepository()
        event = outbox.add(self.make_event())
        redis = FakeRedis(fail_first=True)
        relay = OutboxRelay(outbox=outbox, client=redis, stream="handoff:events")

        assert relay.poll_once() == 0
        row = OutboxEventRow.objects.using("session").get(id=event.id)
        assert row.status == "pending"
        assert row.attempts == 1
        assert row.published_at is None

        assert relay.poll_once() == 1
        row.refresh_from_db(using="session")
        assert row.status == "published"
        assert row.attempts == 2
        assert len(redis.entries) == 1
        assert json.loads(redis.entries[0][1]["event"])["stage"] == "formulation"

    @pytest.mark.django_db(transaction=True, databases=["default", "session"])
    def test_relay_loop_recovers_after_database_connection_is_closed(self, monkeypatch) -> None:
        outbox = DjangoOutboxRepository()
        outbox.add(self.make_event())
        redis = FakeRedis()
        relay = OutboxRelay(outbox=outbox, client=redis, stream="handoff:events")
        connection = connections["session"]
        connection.ensure_connection()
        connection.connection.close()
        connection.close_at = 0
        calls = 0
        original_poll = relay.poll_once

        def poll_twice():
            nonlocal calls
            calls += 1
            result = original_poll()
            if calls == 2:
                raise StopLoop
            return result

        monkeypatch.setattr(relay, "poll_once", poll_twice)
        with pytest.raises(StopLoop):
            relay.run_forever()

        assert calls == 2
        assert len(redis.entries) == 1
