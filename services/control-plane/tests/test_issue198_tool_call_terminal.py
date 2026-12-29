from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest
from adapter.db.event_repository import DjangoEventRepository
from adapter.db.repositories import DjangoSessionRepository
from adapter.db.session.models import InboxReceipt, TaskEventOutbox
from adapter.db.session.models import Session as SessionRow
from adapter.db.session.models import ToolCall as ToolCallRow
from adapter.events.consumer import EventConsumer
from application.events.model import EventInput
from application.events.use_case import DispatchTaskEvents, ReceiveEvent
from sextans.contracts import RuntimeRunRequest, SSEEvent, SSEEventType


class UnusedRedisClient:
    """Placeholder so EventConsumer never opens a real Redis connection."""


class RecordingGateway:
    """AgentRuntimeGateway double recording dispatched run requests."""

    def __init__(self) -> None:
        self.requests: list[RuntimeRunRequest] = []

    def start_run(self, request: RuntimeRunRequest) -> str:
        self.requests.append(request)
        return request.run_id or "run-x"

    def resume(self, resume: Any, idempotency_key: str) -> str:
        return idempotency_key

    def cancel(self, request: Any) -> bool:
        return False


@pytest.mark.django_db(databases=["default", "session"], transaction=True)
class TestSolveModelToolCallTerminalPersistence:
    def make_session(self, **overrides: Any) -> SessionRow:
        now = datetime.now(UTC)
        values: dict[str, Any] = {
            "id": uuid4(),
            "tenant_id": uuid4(),
            "user_id": uuid4(),
            "kind": "research_task",
            "status": "active",
            "run_state": "waiting",
            "active_run_id": None,
            "title": "正式求解投影测试",
            "created_at": now,
            "updated_at": now,
        }
        values.update(overrides)
        return SessionRow.objects.using("session").create(**values)

    def consumer(self) -> EventConsumer:
        return EventConsumer(group=f"issue198-cp-{uuid4().hex[:8]}", client=UnusedRedisClient())

    def event(
        self, session: SessionRow, kind: SSEEventType, data: dict[str, Any], event_id: str
    ) -> SSEEvent:
        return SSEEvent(
            id=event_id,
            type=kind,
            session_id=str(session.id),
            data=data,
            created_at=datetime.now(UTC),
        )

    def started_payload(self, session: SessionRow, tool_call_id: str) -> dict[str, Any]:
        return {
            "tenant_id": str(session.tenant_id),
            "tool_call_id": tool_call_id,
            "tool_name": "solve_model",
            "mcp_server": "numerics",
            "input": {"code": "print(1)", "params": {}},
            "review_result": "allow",
        }

    def completed_payload(
        self, session: SessionRow, tool_call_id: str, **overrides: Any
    ) -> dict[str, Any]:
        data: dict[str, Any] = {
            "tenant_id": str(session.tenant_id),
            "tool_call_id": tool_call_id,
            "tool_name": "solve_model",
            "status": "success",
            "output": {
                "ok": True,
                "mcp_server": "numerics",
                "tool_name": "solve_model",
                "run_status": "succeeded",
                "metrics": {"free_energy": -4.21},
            },
            "error": None,
            "duration_ms": 1234,
            "review_result": "allow",
        }
        data.update(overrides)
        return data

    def test_pending_started_row_has_null_output_then_closes_on_completed(self) -> None:
        session = self.make_session()
        consumer = self.consumer()
        consumer.handle_event(
            self.event(
                session,
                SSEEventType.TOOL_CALL_STARTED,
                self.started_payload(session, "call-1"),
                "e-start",
            )
        )
        pending = ToolCallRow.objects.using("session").get(
            session_id=session.id, tool_call_id="call-1"
        )
        assert pending.status == "pending"
        assert pending.output is None
        assert pending.mcp_server == "numerics"

        consumer.handle_event(
            self.event(
                session,
                SSEEventType.TOOL_CALL_COMPLETED,
                self.completed_payload(session, "call-1"),
                "e-done",
            )
        )
        rows = list(
            ToolCallRow.objects.using("session").filter(
                session_id=session.id, tool_call_id="call-1"
            )
        )
        assert len(rows) == 1
        row = rows[0]
        assert row.status == "success"
        assert row.output["run_status"] == "succeeded"
        assert row.mcp_server == "numerics"
        assert row.review_result == "allow"

    def test_completed_before_started_keeps_mcp_server_and_terminal_status(self) -> None:
        session = self.make_session()
        consumer = self.consumer()
        consumer.handle_event(
            self.event(
                session,
                SSEEventType.TOOL_CALL_COMPLETED,
                self.completed_payload(session, "call-oo"),
                "e-done-first",
            )
        )
        after_completed = ToolCallRow.objects.using("session").get(
            session_id=session.id, tool_call_id="call-oo"
        )
        assert after_completed.status == "success"
        assert after_completed.mcp_server == "numerics"

        consumer.handle_event(
            self.event(
                session,
                SSEEventType.TOOL_CALL_STARTED,
                self.started_payload(session, "call-oo"),
                "e-start-late",
            )
        )
        final = ToolCallRow.objects.using("session").get(
            session_id=session.id, tool_call_id="call-oo"
        )
        assert final.status == "success"
        assert final.mcp_server == "numerics"
        assert final.output["run_status"] == "succeeded"

    def test_repository_backfills_only_unknown_mcp_server(self) -> None:
        session = self.make_session()
        repo = DjangoSessionRepository()
        now = datetime.now(UTC)

        # 1. Existing non-unknown mcp_server is never clobbered when output has none or another.
        repo.record_tool_call_started(
            tenant_id=session.tenant_id,
            session_id=session.id,
            tool_call_id="keep-server",
            tool_name="solve_model",
            mcp_server="numerics",
            input={"code": "print(1)"},
            review_result="allow",
            now=now,
        )
        repo.record_tool_call_completed(
            tenant_id=session.tenant_id,
            session_id=session.id,
            tool_call_id="keep-server",
            tool_name="solve_model",
            status="success",
            output={"run_status": "succeeded", "mcp_server": "other"},
            error=None,
            duration_ms=5,
            review_result="allow",
            now=now,
        )
        kept = ToolCallRow.objects.using("session").get(
            session_id=session.id, tool_call_id="keep-server"
        )
        assert kept.mcp_server == "numerics"

        # 2. Existing unknown row is backfilled from output.mcp_server on completion update.
        repo.record_tool_call_completed(
            tenant_id=session.tenant_id,
            session_id=session.id,
            tool_call_id="unknown-then-backfill",
            tool_name="solve_model",
            status="pending",
            output=None,
            error=None,
            duration_ms=0,
            review_result="allow",
            now=now,
        )
        before = ToolCallRow.objects.using("session").get(
            session_id=session.id, tool_call_id="unknown-then-backfill"
        )
        assert before.mcp_server == "unknown"
        repo.record_tool_call_completed(
            tenant_id=session.tenant_id,
            session_id=session.id,
            tool_call_id="unknown-then-backfill",
            tool_name="solve_model",
            status="success",
            output={"mcp_server": "numerics", "run_status": "succeeded"},
            error=None,
            duration_ms=10,
            review_result="allow",
            now=now,
        )
        after = ToolCallRow.objects.using("session").get(
            session_id=session.id, tool_call_id="unknown-then-backfill"
        )
        assert after.mcp_server == "numerics"

        # 3. Non-string or blank mcp_server falls back to unknown on create, never corrupts update.
        for suffix, bad_value in (("none", None), ("blank", "   "), ("int", 123)):
            tid = f"bad-server-{suffix}"
            row = repo.record_tool_call_completed(
                tenant_id=session.tenant_id,
                session_id=session.id,
                tool_call_id=tid,
                tool_name="solve_model",
                status="success",
                output={"mcp_server": bad_value, "run_status": "succeeded"},
                error=None,
                duration_ms=0,
                review_result="allow",
                now=now,
            )
            fetched = ToolCallRow.objects.using("session").get(
                session_id=session.id, tool_call_id=tid
            )
            assert fetched.mcp_server == "unknown"
            assert row.status == "success"

    def test_domain_failed_timeout_and_operation_failed_projection(self) -> None:
        session = self.make_session()
        consumer = self.consumer()
        cases = [
            (
                "call-failed",
                "success",
                {"ok": True, "mcp_server": "numerics", "run_status": "failed"},
                "success",
                "failed",
                None,
            ),
            (
                "call-timeout",
                "success",
                {"ok": True, "mcp_server": "numerics", "run_status": "timeout"},
                "success",
                "timeout",
                None,
            ),
            (
                "call-op-error",
                "error",
                None,
                "error",
                None,
                {"code": "UPSTREAM_UNAVAILABLE", "message": "基础设施故障"},
            ),
        ]
        for idx, (tid, status, output, expected_status, expected_run, error) in enumerate(
            cases
        ):
            consumer.handle_event(
                self.event(
                    session,
                    SSEEventType.TOOL_CALL_STARTED,
                    self.started_payload(session, tid),
                    f"es-{idx}",
                )
            )
            consumer.handle_event(
                self.event(
                    session,
                    SSEEventType.TOOL_CALL_COMPLETED,
                    self.completed_payload(
                        session,
                        tid,
                        status=status,
                        output=output,
                        error=error,
                    ),
                    f"ec-{idx}",
                )
            )
            row = ToolCallRow.objects.using("session").get(
                session_id=session.id, tool_call_id=tid
            )
            assert row.status == expected_status
            assert row.mcp_server == "numerics"
            if output is not None:
                assert row.output["run_status"] == expected_run

    @pytest.mark.parametrize("released", [False, True])
    def test_solve_completion_stays_in_inbox_during_human_interrupt_gate(
        self, released: bool
    ) -> None:
        op_id = f"{uuid4()}:call-solve-gate"
        session = self.make_session(
            run_state="interrupted",
            active_run_id="gated-run",
            waiting_for=[{"operation_id": op_id}],
        )
        events = DjangoEventRepository()
        runtime = RecordingGateway()
        if released:
            events.release_run(session.id, "gated-run")
        ReceiveEvent(events).execute(
            EventInput(
                research_task_id=session.id,
                actor_kind="main_assistant",
                actor_id="main",
                type="mcp.operation.completed",
                correlation_id="call-solve-gate",
                causal_id=op_id,
                event_id="solve-completion-during-gate",
                payload={
                    "operation_id": op_id,
                    "tool_call_id": "call-solve-gate",
                    "tool_name": "solve_model",
                    "run_id": str(uuid4()),
                    "output": {
                        "ok": True,
                        "mcp_server": "numerics",
                        "run_status": "succeeded",
                        "metrics": {"gap": 1.23},
                    },
                    "error": None,
                },
            )
        )
        result = DispatchTaskEvents(events, runtime).execute(session.id)
        assert result.started is False
        assert runtime.requests == []

        receipt = InboxReceipt.objects.using("session").get(
            event_id="solve-completion-during-gate"
        )
        assert receipt.status == "received"
        assert not TaskEventOutbox.objects.using("session").filter(
            task_id=session.id, event_type="main.run.requested"
        ).exists()
        refreshed = SessionRow.objects.using("session").get(id=session.id)
        assert refreshed.run_state == "interrupted"
        assert refreshed.waiting_for == [{"operation_id": op_id}]
