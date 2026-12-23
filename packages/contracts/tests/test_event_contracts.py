from __future__ import annotations

from sextans_contracts import EventReceipt


def test_event_receipt_round_trips_runtime_durable_identity() -> None:
    receipt = EventReceipt(
        event_id="event-9", research_task_id="0190f000-0000-7000-8000-000000000001", sequence=7
    )
    assert EventReceipt.model_validate_json(receipt.model_dump_json()).sequence == 7
