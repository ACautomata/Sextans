from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from adapter.db.identity.models import Tenant as TenantRow
from adapter.db.identity.models import User as UserRow
from adapter.db.repositories import DjangoSessionRepository
from adapter.db.session.models import ToolCall as ToolCallRow
from adapter.events.consumer import EventConsumer
from application.session.model import Session
from sextans.contracts import SSEEvent, SSEEventType


class FakeRedis:
    def __init__(self) -> None:
        self.unread: dict[str, list[tuple[str, dict]]] = {}
        self.registry: dict[str, float] = {}

    def add(self, key: str, entry_id: str, fields: dict) -> None:
        self.unread.setdefault(key, []).append((entry_id, fields))
        self.registry[key] = float("inf")

    def scan_iter(self, match: str | None = None):
        return list(self.unread.keys())

    def zadd(self, name: str, mapping: dict[str, float]) -> int:
        self.registry.update(mapping)
        return len(mapping)

    def zremrangebyscore(self, name: str, min: float | str, max: float | str) -> int:
        return 0

    def zrangebyscore(self, name: str, min: float | str, max: float | str) -> list[str]:
        return list(self.registry)

    def zrem(self, name: str, *members: str) -> int:
        for member in members:
            self.registry.pop(member, None)
        return len(members)

    def exists(self, key: str) -> int:
        return int(key in self.registry)

    def xgroup_create(self, key: str, group: str, id: str = "0", mkstream: bool = False):
        return True

    def xreadgroup(self, group, consumer, streams, count=None, block=None):
        response = []
        for key in streams:
            entries = self.unread.pop(key, [])
            if entries:
                response.append((key, entries))
        return response

    def xautoclaim(self, key, group, consumer, min_idle_time, start_id="0-0", count=None):
        return ("0-0", [], [])

    def xack(self, key: str, group: str, *ids: str) -> int:
        return len(ids)


class FakeAudit:
    def __init__(self) -> None:
        self.entries: list[Any] = []

    def record(self, **kwargs) -> None:
        self.entries.append(SimpleNamespace(**kwargs))


class TestToolCallPersistence:
    def make_session(self) -> Session:
        tenant = TenantRow.objects.using("default").create(
            name="演示租户", slug=f"demo-{uuid4().hex[:8]}"
        )
        user = UserRow.objects.using("default").create(
            tenant=tenant,
            username=f"user-{uuid4().hex[:8]}",
            role="member",
            password_hash="not-a-real-hash",
        )
        session = Session.create(
            tenant_id=tenant.id,
            user_id=user.id,
            title="分子筛查",
            now=datetime.now(UTC),
        )
        DjangoSessionRepository().add(session)
        return session

    def make_event(
        self, session: Session, event_type: SSEEventType, data: dict[str, Any], event_id: str
    ) -> SSEEvent:
        return SSEEvent(
            id=event_id,
            type=event_type,
            session_id=str(session.id),
            data=data,
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

    def started_data(self, session: Session) -> dict[str, Any]:
        return {
            "tenant_id": str(session.tenant_id),
            "tool_call_id": "call-1",
            "tool_name": "search_compounds",
            "mcp_server": "compound",
            "input": {"query": "碳酸乙烯酯", "top_k": 5},
            "review_result": "allow",
        }

    def completed_data(self, session: Session, **overrides: Any) -> dict[str, Any]:
        data: dict[str, Any] = {
            "tenant_id": str(session.tenant_id),
            "tool_call_id": "call-1",
            "tool_name": "search_compounds",
            "status": "success",
            "output": {
                "ok": True,
                "schema_version": "1",
                "query": "碳酸乙烯酯",
                "items": [{"compound_id": "c1", "name": "碳酸乙烯酯"}],
                "total": 1,
                "summary": "检索「碳酸乙烯酯」共命中 1 个化合物",
            },
            "error": None,
            "duration_ms": 37,
            "review_result": "allow",
        }
        data.update(overrides)
        return data

    def make_consumer(self, session: Session) -> tuple[EventConsumer, FakeRedis, FakeAudit]:
        redis = FakeRedis()
        audit = FakeAudit()
        consumer = EventConsumer(
            group="test-group",
            client=redis,
            audit=audit,
            claim_idle_ms=0,
        )
        return consumer, redis, audit

    @pytest.mark.django_db(databases=["default", "session"])
    def test_tool_call_started_and_completed_persist_tool_call_row(self) -> None:
        session = self.make_session()
        consumer, redis, audit = self.make_consumer(session)
        stream = f"session:{session.id}:events"
        redis.add(
            stream,
            "1-0",
            {
                "event": self.make_event(
                    session, SSEEventType.TOOL_CALL_STARTED, self.started_data(session), "e1"
                ).model_dump_json()
            },
        )
        redis.add(
            stream,
            "2-0",
            {
                "event": self.make_event(
                    session, SSEEventType.TOOL_CALL_COMPLETED, self.completed_data(session), "e2"
                ).model_dump_json()
            },
        )

        assert consumer.poll_once(block_ms=0) == 2

        row = ToolCallRow.objects.using("session").get(session_id=session.id, tool_call_id="call-1")
        assert row.tenant_id == session.tenant_id
        assert row.mcp_server == "compound"
        assert row.tool_name == "search_compounds"
        assert row.input == {"query": "碳酸乙烯酯", "top_k": 5}
        assert row.review_result == "allow"
        assert row.status == "success"
        assert row.output["ok"] is True
        assert row.output["items"][0]["name"] == "碳酸乙烯酯"
        assert row.duration_ms == 37
        assert row.error is None
        assert [entry.action for entry in audit.entries] == ["tool_call.completed"]
        assert audit.entries[0].outcome == "success"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_tool_call_error_envelope_is_persisted(self) -> None:
        session = self.make_session()
        consumer, redis, audit = self.make_consumer(session)
        stream = f"session:{session.id}:events"
        error = {
            "code": "INVALID_INPUT",
            "message": "查询参数不符合要求",
            "retryable": False,
            "details": {},
        }
        redis.add(
            stream,
            "1-0",
            {
                "event": self.make_event(
                    session, SSEEventType.TOOL_CALL_STARTED, self.started_data(session), "e1"
                ).model_dump_json()
            },
        )
        redis.add(
            stream,
            "2-0",
            {
                "event": self.make_event(
                    session,
                    SSEEventType.TOOL_CALL_COMPLETED,
                    self.completed_data(
                        session,
                        status="error",
                        output={"ok": False, "error": error},
                        error=error,
                        duration_ms=5,
                    ),
                    "e2",
                ).model_dump_json()
            },
        )

        assert consumer.poll_once(block_ms=0) == 2

        row = ToolCallRow.objects.using("session").get(session_id=session.id, tool_call_id="call-1")
        assert row.status == "error"
        assert row.error == error
        assert row.output["ok"] is False
        assert audit.entries[0].outcome == "error"

    @pytest.mark.django_db(databases=["default", "session"])
    @pytest.mark.parametrize("terminal_status", ["success", "error", "timeout"])
    def test_redelivered_tool_started_does_not_reset_finished_tool_call(
        self,
        terminal_status: str,
    ) -> None:
        session = self.make_session()
        consumer, redis, audit = self.make_consumer(session)
        stream = f"session:{session.id}:events"
        error = (
            {"code": "TOOL_FAILED", "message": "执行失败", "retryable": False, "details": {}}
            if terminal_status != "success"
            else None
        )
        started_event = self.make_event(
            session, SSEEventType.TOOL_CALL_STARTED, self.started_data(session), "e1"
        ).model_dump_json()
        redis.add(stream, "1-0", {"event": started_event})
        redis.add(
            stream,
            "2-0",
            {
                "event": self.make_event(
                    session,
                    SSEEventType.TOOL_CALL_COMPLETED,
                    self.completed_data(
                        session,
                        status=terminal_status,
                        output={"ok": terminal_status == "success"},
                        error=error,
                        duration_ms=11,
                    ),
                    "e2",
                ).model_dump_json()
            },
        )
        redis.add(stream, "3-0", {"event": started_event})

        assert consumer.poll_once(block_ms=0) == 3

        row = ToolCallRow.objects.using("session").get(session_id=session.id, tool_call_id="call-1")
        assert row.status == terminal_status
        assert row.output == {"ok": terminal_status == "success"}
        assert row.error == error
        assert row.duration_ms == 11

    @pytest.mark.django_db(databases=["default", "session"])
    def test_redelivered_review_decided_does_not_reset_finished_tool_call(self) -> None:
        session = self.make_session()
        consumer, redis, audit = self.make_consumer(session)
        stream = f"session:{session.id}:events"
        review = {
            "tenant_id": str(session.tenant_id),
            "tool_call_id": "call-1",
            "tool_name": "search_compounds",
            "mcp_server": "compound",
            "input": {"query": "碳酸乙烯酯"},
            "decision": "escalate",
            "reason": "需人工确认",
            "rule": "classifier",
            "review_mode": "auto",
        }
        review_event = self.make_event(
            session, SSEEventType.REVIEW_DECIDED, review, "e-review"
        ).model_dump_json()
        redis.add(stream, "1-0", {"event": review_event})
        redis.add(
            stream,
            "2-0",
            {
                "event": self.make_event(
                    session, SSEEventType.TOOL_CALL_STARTED, self.started_data(session), "e1"
                ).model_dump_json()
            },
        )
        redis.add(
            stream,
            "3-0",
            {
                "event": self.make_event(
                    session, SSEEventType.TOOL_CALL_COMPLETED, self.completed_data(session), "e2"
                ).model_dump_json()
            },
        )
        redis.add(stream, "4-0", {"event": review_event})

        assert consumer.poll_once(block_ms=0) == 4

        row = ToolCallRow.objects.using("session").get(session_id=session.id, tool_call_id="call-1")
        assert row.status == "success"
        assert row.output["ok"] is True
        assert row.duration_ms == 37
        assert row.review_result == "allow"

    @pytest.mark.django_db(databases=["default", "session"])
    def test_redelivered_review_denied_is_idempotent(self) -> None:
        session = self.make_session()
        consumer, redis, audit = self.make_consumer(session)
        stream = f"session:{session.id}:events"
        review = {
            "tenant_id": str(session.tenant_id),
            "tool_call_id": "call-1",
            "tool_name": "search_compounds",
            "mcp_server": "compound",
            "input": {"query": "碳酸乙烯酯"},
            "decision": "deny",
            "reason": "超出任务范围",
            "rule": "classifier",
            "review_mode": "auto",
        }
        review_event = self.make_event(
            session, SSEEventType.REVIEW_DECIDED, review, "e-review"
        ).model_dump_json()
        redis.add(stream, "1-0", {"event": review_event})
        redis.add(stream, "2-0", {"event": review_event})

        assert consumer.poll_once(block_ms=0) == 2

        row = ToolCallRow.objects.using("session").get(session_id=session.id, tool_call_id="call-1")
        assert row.status == "error"
        assert row.review_result == "deny"
        assert row.error == {"code": "REVIEW_DENIED", "message": "超出任务范围"}
