import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError
from sextans.contracts import (
    SCHEMA_VERSION,
    ErrorCode,
    ErrorEventData,
    InterruptAction,
    InterruptResponse,
    MessageCompletedData,
    MessageStatus,
    ReviewDecision,
    ReviewMode,
    RunCancelled,
    RunCompletedData,
    RunState,
    RunStatus,
    RuntimeCancelRequest,
    RuntimeMessage,
    RuntimeResumeRequest,
    RuntimeRunRequest,
    SchemaExporter,
    SessionStatusData,
    SSEEvent,
    SSEEventType,
)

SCHEMA_DIR = Path(__file__).resolve().parents[1] / "schemas"


class TestContracts:
    def test_sse_event_envelope_shape(self) -> None:
        event = SSEEvent(
            id="1-0",
            type=SSEEventType.MESSAGE_DELTA,
            session_id="s1",
            data={"delta": "hi"},
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        dumped = json.loads(event.model_dump_json())
        assert dumped["schema_version"] == SCHEMA_VERSION
        assert dumped["type"] == "message.delta"
        assert set(dumped) == {"schema_version", "id", "type", "session_id", "data", "created_at"}

    def test_json_schema_snapshots_match(self) -> None:
        for filename, schema in SchemaExporter.export().items():
            snapshot = json.loads((SCHEMA_DIR / filename).read_text())
            assert schema == snapshot, f"{filename} drifted; run `make schemas`"

    def test_review_and_resume_contracts(self) -> None:
        request = RuntimeResumeRequest(
            session_id="0190f000-0000-7000-8000-000000000002",
            tenant_id="0190f000-0000-7000-8000-000000000001",
            user_id="0190f000-0000-7000-8000-000000000003",
            interrupt_id="gate-1",
            idempotency_key="idem-1",
            response=InterruptResponse(action=InterruptAction.EDIT, args={"top_k": 5}),
            request_id="req-1",
        )
        dumped = request.model_dump(mode="json")
        assert dumped["response"]["action"] == "edit"
        assert dumped["response"]["args"] == {"top_k": 5}
        assert ReviewDecision.ESCALATE.value == "escalate"
        assert ReviewMode.AUTO.value == "auto"

    def test_run_request_carries_review_mode_and_active_skills(self) -> None:
        request = RuntimeRunRequest(
            session_id="0190f000-0000-7000-8000-000000000002",
            tenant_id="0190f000-0000-7000-8000-000000000001",
            user_id="0190f000-0000-7000-8000-000000000003",
            message=RuntimeMessage(
                id="0190f000-0000-7000-8000-000000000004",
                seq=1,
                content=[{"type": "text", "text": "hi"}],
            ),
            request_id="req-1",
        )
        assert request.review_mode == ReviewMode.AUTO
        assert request.active_skills == []
        assert request.session_kind == "research_task"
        assert not hasattr(request, "stage")
        dumped = request.model_dump(mode="json")
        assert "stage" not in dumped
        assert dumped["session_kind"] == "research_task"
        with pytest.raises(ValidationError):
            RuntimeRunRequest(
                session_id="0190f000-0000-7000-8000-000000000002",
                tenant_id="0190f000-0000-7000-8000-000000000001",
                user_id="0190f000-0000-7000-8000-000000000003",
                session_kind="legacy_stage",
                message=RuntimeMessage(
                    id="0190f000-0000-7000-8000-000000000004",
                    seq=1,
                    content=[{"type": "text", "text": "hi"}],
                ),
                request_id="req-1",
            )

    def test_run_and_resume_requests_carry_an_optional_preallocated_run_id(self) -> None:
        message = RuntimeMessage(
            id="0190f000-0000-7000-8000-000000000004",
            seq=1,
            content=[{"type": "text", "text": "hi"}],
        )
        default_run = RuntimeRunRequest(
            session_id="0190f000-0000-7000-8000-000000000002",
            tenant_id="0190f000-0000-7000-8000-000000000001",
            user_id="0190f000-0000-7000-8000-000000000003",
            message=message,
            request_id="req-1",
        )
        assert default_run.run_id is None
        allocated_run = default_run.model_copy(update={"run_id": "run-allocated"})
        assert allocated_run.run_id == "run-allocated"

        resume = RuntimeResumeRequest(
            session_id="0190f000-0000-7000-8000-000000000002",
            tenant_id="0190f000-0000-7000-8000-000000000001",
            user_id="0190f000-0000-7000-8000-000000000003",
            interrupt_id="gate-1",
            idempotency_key="idem-1",
            response=InterruptResponse(action=InterruptAction.CONFIRM),
            request_id="req-2",
        )
        assert resume.run_id is None
        assert resume.model_copy(update={"run_id": "run-resume"}).run_id == "run-resume"

    def test_run_lifecycle_contracts_cover_cancel_and_status(self) -> None:
        completed = MessageCompletedData(
            run_id="run-1",
            tenant_id="t1",
            content=[{"type": "text", "text": "部分输出"}],
            status=MessageStatus.CANCELLED,
        )
        assert completed.model_dump(mode="json")["status"] == "cancelled"
        assert MessageCompletedData(
            run_id="run-1", tenant_id="t1", content=[{"type": "text", "text": "完整"}]
        ).status == MessageStatus.COMPLETED

        status = SessionStatusData(tenant_id="t1", run_id="run-1", status=RunState.INTERRUPTED)
        assert status.model_dump(mode="json")["status"] == "interrupted"
        assert RunState.IDLE.value == "idle"
        assert RunCompletedData(run_id="run-1", status=RunStatus.CANCELLED).status == "cancelled"
        error = ErrorEventData(
            run_id="run-1", tenant_id="t1", code=ErrorCode.TIMEOUT, message="回复生成超时，请重试"
        )
        assert error.model_dump(mode="json")["code"] == "TIMEOUT"
        cancel = RuntimeCancelRequest(
            session_id="0190f000-0000-7000-8000-000000000002",
            tenant_id="0190f000-0000-7000-8000-000000000001",
            user_id="0190f000-0000-7000-8000-000000000003",
            run_id="run-1",
            request_id="req-1",
        )
        assert cancel.run_id == "run-1"
        assert RunCancelled(cancelled=True, run_id="run-1").cancelled is True
