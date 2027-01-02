from __future__ import annotations

from uuid import uuid4

import pytest
from pydantic import ValidationError
from sextans.contracts import (
    MemoryCardKind,
    MemoryCardListOutput,
    MemoryCardState,
    MemoryCardTombstonedData,
    MemoryCardView,
    MemoryCardWrittenData,
    SSEEventType,
)


class MemoryCardContractFactory:
    def view(self, **overrides) -> MemoryCardView:
        values = {
            "card_id": uuid4(),
            "tenant_id": uuid4(),
            "session_id": uuid4(),
            "key": "goal/main",
            "version": 1,
            "kind": MemoryCardKind.GOAL,
            "value": "验证低温配方",
            "refs": [uuid4()],
            "tags": ["配方"],
            "pinned": True,
            "state": MemoryCardState.ACTIVE,
            "author_user_id": uuid4(),
            "actor_kind": "main_assistant",
            "actor_id": "main",
            "actor_role": "member",
            "content_sha256": "a" * 64,
            "created_at": "2026-01-02T00:00:00Z",
        }
        values.update(overrides)
        return MemoryCardView.model_validate(values)


CARDS = MemoryCardContractFactory()


class TestMemoryCardContracts:
    def test_card_view_round_trips_pinned_and_unpinned_fields(self) -> None:
        card = CARDS.view()
        restored = MemoryCardView.model_validate_json(card.model_dump_json())
        assert restored == card
        assert restored.pinned is True
        assert restored.kind is MemoryCardKind.GOAL
        assert restored.provenance == "agent_summary"
        unpinned = CARDS.view(pinned=False, kind="bookmark")
        assert unpinned.pinned is False
        assert unpinned.kind is MemoryCardKind.BOOKMARK

    def test_card_list_output_carries_cards_for_one_session(self) -> None:
        output = MemoryCardListOutput(session_id=uuid4(), cards=[CARDS.view()])
        dumped = output.model_dump(mode="json")
        assert dumped["ok"] is True
        assert dumped["schema_version"] == "1"
        assert dumped["cards"][0]["key"] == "goal/main"
        assert MemoryCardListOutput.model_validate(dumped).cards[0].key == "goal/main"

    def test_card_events_payloads_carry_the_card_and_reference_fields(self) -> None:
        card = CARDS.view()
        written = MemoryCardWrittenData(
            tenant_id=str(card.tenant_id),
            card=card,
            superseded_card_id=str(uuid4()),
        )
        tombstoned = MemoryCardTombstonedData(
            tenant_id=str(card.tenant_id),
            card=card.model_copy(
                update={"value": None, "state": MemoryCardState.TOMBSTONED, "pinned": False}
            ),
            forgotten_card_id=str(card.card_id),
        )
        assert written.model_dump(mode="json")["card"]["pinned"] is True
        assert tombstoned.model_dump(mode="json")["card"]["value"] is None
        assert tombstoned.forgotten_card_id == str(card.card_id)

    def test_rejects_unknown_kind_and_malformed_digest(self) -> None:
        with pytest.raises(ValidationError):
            CARDS.view(kind="bogus")
        with pytest.raises(ValidationError):
            CARDS.view(content_sha256="not-a-digest")
        with pytest.raises(ValidationError):
            CARDS.view(extra="x")

    def test_sse_event_types_use_card_names_and_drop_legacy_memory_events(self) -> None:
        assert SSEEventType.MEMORY_CARD_WRITTEN.value == "memory.card.written"
        assert SSEEventType.MEMORY_CARD_TOMBSTONED.value == "memory.card.tombstoned"
        assert SSEEventType.MEMORY_CARD_SUGGESTED.value == "memory.card.suggested"
        assert SSEEventType.MEMORY_CARD_DECIDED.value == "memory.card.decided"
        values = {item.value for item in SSEEventType}
        assert not {value for value in values if value.startswith("memory.index.")}
        assert "memory.hot_note.updated" not in values
