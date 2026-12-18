import json
from datetime import UTC, datetime
from pathlib import Path

from sextans_contracts import (
    SCHEMA_VERSION,
    InterruptAction,
    InterruptResponse,
    ReviewDecision,
    ReviewMode,
    RuntimeMessage,
    RuntimeResumeRequest,
    RuntimeRunRequest,
    SchemaExporter,
    SSEEvent,
    SSEEventType,
)

SCHEMA_DIR = Path(__file__).resolve().parents[1] / "schemas"


def test_sse_event_envelope_shape() -> None:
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


def test_json_schema_snapshots_match() -> None:
    for filename, schema in SchemaExporter.export().items():
        snapshot = json.loads((SCHEMA_DIR / filename).read_text())
        assert schema == snapshot, f"{filename} drifted; run scripts/export_schemas.py"


def test_review_and_resume_contracts() -> None:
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


def test_run_request_carries_review_mode_and_active_skills() -> None:
    request = RuntimeRunRequest(
        session_id="0190f000-0000-7000-8000-000000000002",
        tenant_id="0190f000-0000-7000-8000-000000000001",
        user_id="0190f000-0000-7000-8000-000000000003",
        stage="molecule",
        message=RuntimeMessage(
            id="0190f000-0000-7000-8000-000000000004",
            seq=1,
            content=[{"type": "text", "text": "hi"}],
        ),
        request_id="req-1",
    )
    assert request.review_mode == ReviewMode.AUTO
    assert request.active_skills == []
