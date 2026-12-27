from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID

from adapter.events.consumer import EventConsumer
from sextans.contracts import SSEEvent, SSEEventType

TENANT_ID = UUID("0190f000-0000-7000-8000-000000000001")
SESSION_ID = UUID("0190f000-0000-7000-8000-000000000002")
STREAM = f"session:{SESSION_ID}:events"


class FakeRedis:
    def __init__(self) -> None:
        self.unread: dict[str, list[tuple[str, dict]]] = {}
        self.registry: dict[str, float] = {}
        self.acked: list[tuple[str, tuple[str, ...]]] = []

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
        self.acked.append((key, ids))
        return len(ids)


class FakeRecord:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def execute(self, tenant_id, session_id, content, event_id, status="completed", stream_id=None):
        self.calls.append((tenant_id, session_id, content, event_id))


class FakeToolCalls:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def review_decided(self, **kwargs):
        self.calls.append(("review_decided", kwargs))

    def started(self, **kwargs):
        self.calls.append(("started", kwargs))

    def completed(self, **kwargs):
        self.calls.append(("completed", kwargs))


class FakeConfirmations:
    def __init__(self) -> None:
        self.events = []

    def record_requested(self, event) -> None:
        self.events.append(event)

    def record_resolved(self, event) -> None:
        self.events.append(event)


class FakeAudit:
    def __init__(self) -> None:
        self.entries: list[Any] = []

    def record(self, **kwargs) -> None:
        self.entries.append(SimpleNamespace(**kwargs))


class TestReviewConsumer:
    def make_event(
        self, event_type: SSEEventType, data: dict[str, Any], event_id: str = "evt-1"
    ) -> SSEEvent:
        return SSEEvent(
            id=event_id,
            type=event_type,
            session_id=str(SESSION_ID),
            data=data,
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

    def make_consumer(
        self,
    ) -> tuple[EventConsumer, FakeRedis, FakeRecord, FakeToolCalls, FakeAudit]:
        redis = FakeRedis()
        record = FakeRecord()
        tool_calls = FakeToolCalls()
        audit = FakeAudit()
        consumer = EventConsumer(
            group="test-group",
            client=redis,
            record=record,
            audit=audit,
            tool_calls=tool_calls,
            claim_idle_ms=0,
            confirmations=FakeConfirmations(),
        )
        return consumer, redis, record, tool_calls, audit

    def review_data(self, decision: str = "allow", reason: str = "常规查询") -> dict[str, Any]:
        return {
            "tenant_id": str(TENANT_ID),
            "tool_call_id": "call-1",
            "tool_name": "search_compounds",
            "mcp_server": "compound",
            "input": {"query": "成膜添加剂"},
            "decision": decision,
            "reason": reason,
            "rule": "classifier",
            "review_mode": "auto",
        }

    def test_review_decided_persists_tool_call_and_audit_without_payload(self) -> None:
        consumer, redis, _record, tool_calls, audit = self.make_consumer()
        redis.add(
            STREAM,
            "1-0",
            {
                "event": self.make_event(
                    SSEEventType.REVIEW_DECIDED, self.review_data()
                ).model_dump_json()
            },
        )

        assert consumer.poll_once(block_ms=0) == 1
        kind, kwargs = tool_calls.calls[0]
        assert kind == "review_decided"
        assert kwargs["tool_call_id"] == "call-1"
        assert kwargs["decision"] == "allow"
        assert kwargs["reason"] == "常规查询"
        assert kwargs["mcp_server"] == "compound"
        assert len(audit.entries) == 1
        entry = audit.entries[0]
        assert entry.action == "tool_call.reviewed"
        assert entry.outcome == "success"
        assert entry.detail["decision"] == "allow"
        assert "input" not in entry.detail

    def test_review_deny_is_audited_as_denied(self) -> None:
        consumer, redis, _record, tool_calls, audit = self.make_consumer()
        redis.add(
            STREAM,
            "1-0",
            {
                "event": self.make_event(
                    SSEEventType.REVIEW_DECIDED, self.review_data("deny", "超出当前任务范围")
                ).model_dump_json()
            },
        )
        consumer.poll_once(block_ms=0)
        assert tool_calls.calls[0][1]["decision"] == "deny"
        assert audit.entries[0].outcome == "denied"
        assert audit.entries[0].detail["reason"] == "超出当前任务范围"

    def test_tool_call_started_and_completed_update_tool_call(self) -> None:
        consumer, redis, _record, tool_calls, audit = self.make_consumer()
        started = {
            "tenant_id": str(TENANT_ID),
            "tool_call_id": "call-1",
            "tool_name": "search_compounds",
            "mcp_server": "compound",
            "input": {"query": "成膜添加剂", "top_k": 3},
            "review_result": "escalate",
        }
        completed = {
            "tenant_id": str(TENANT_ID),
            "tool_call_id": "call-1",
            "tool_name": "search_compounds",
            "status": "success",
            "output": {"ok": True, "items": []},
            "error": None,
            "duration_ms": 42,
            "review_result": "escalate",
        }
        redis.add(
            STREAM,
            "1-0",
            {"event": self.make_event(SSEEventType.TOOL_CALL_STARTED, started).model_dump_json()},
        )
        redis.add(
            STREAM,
            "2-0",
            {
                "event": self.make_event(
                    SSEEventType.TOOL_CALL_COMPLETED, completed
                ).model_dump_json()
            },
        )

        assert consumer.poll_once(block_ms=0) == 2
        assert [kind for kind, _ in tool_calls.calls] == ["started", "completed"]
        assert tool_calls.calls[0][1]["input"] == {"query": "成膜添加剂", "top_k": 3}
        assert tool_calls.calls[1][1]["status"] == "success"
        assert tool_calls.calls[1][1]["duration_ms"] == 42
        assert audit.entries[-1].action == "tool_call.completed"
        assert audit.entries[-1].outcome == "success"

    def test_interrupt_requested_and_resolved_are_audited(self) -> None:
        consumer, redis, _record, _tool_calls, audit = self.make_consumer()
        requested = {
            "tenant_id": str(TENANT_ID),
            "run_id": "run-1",
            "interrupt_id": "gate-1",
            "reviews": [
                {
                    "tool_call_id": "call-1",
                    "tool_name": "search_compounds",
                    "mcp_server": "compound",
                    "input": {"query": "成膜添加剂"},
                    "reason": "批量检索需您确认",
                }
            ],
        }
        resolved = {
            "tenant_id": str(TENANT_ID),
            "interrupt_id": "gate-1",
            "action": "reject",
            "decisions": [
                {
                    "tenant_id": str(TENANT_ID),
                    "tool_call_id": "call-1",
                    "tool_name": "search_compounds",
                    "mcp_server": "compound",
                    "input": {"query": "成膜添加剂"},
                    "decision": "deny",
                    "reason": "用户拒绝了该查询",
                    "rule": "human_reject",
                    "review_mode": "auto",
                }
            ],
        }
        redis.add(
            STREAM,
            "1-0",
            {
                "event": self.make_event(
                    SSEEventType.INTERRUPT_REQUESTED, requested
                ).model_dump_json()
            },
        )
        redis.add(
            STREAM,
            "2-0",
            {"event": self.make_event(SSEEventType.INTERRUPT_RESOLVED, resolved).model_dump_json()},
        )

        assert consumer.poll_once(block_ms=0) == 2
        assert [entry.action for entry in audit.entries] == [
            "review.interrupt_requested",
            "review.interrupt_resolved",
        ]
        assert audit.entries[0].detail["reviews"][0]["tool_name"] == "search_compounds"
        assert audit.entries[1].outcome == "denied"
        assert audit.entries[1].detail["action"] == "reject"
