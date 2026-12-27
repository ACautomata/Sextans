from __future__ import annotations

from uuid import uuid4

from sextans.contracts import ActorKind, EventReceipt


class TestEventContracts:
    def test_event_receipt_round_trips_runtime_durable_identity(self) -> None:
        receipt = EventReceipt(
            event_id="event-9", research_task_id="0190f000-0000-7000-8000-000000000001", sequence=7
        )
        assert EventReceipt.model_validate_json(receipt.model_dump_json()).sequence == 7

    def test_actor_kind_converges_runtime_actor_scope_predicates(self) -> None:
        teammate_id = uuid4()
        actor_id = ActorKind.teammate_actor_id(teammate_id)
        assert ActorKind.is_teammate(ActorKind.TEAMMATE)
        assert ActorKind.is_teammate("teammate")
        assert not ActorKind.is_teammate(ActorKind.MAIN_ASSISTANT)
        assert ActorKind.is_main_assistant("main_assistant")
        assert ActorKind.is_runtime_actor("main_assistant")
        assert ActorKind.is_runtime_actor("teammate")
        assert not ActorKind.is_runtime_actor("user")
        assert actor_id == f"teammate:{teammate_id}"
        assert ActorKind.teammate_id_from_actor_id(actor_id) == str(teammate_id)
        assert ActorKind.teammate_id_from_actor_id("main") is None
        assert ActorKind.teammate_id_from_actor_id("teammate:") is None
