from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from runtime.app.context import ContextBudget
from runtime.app.memory.card import (
    CARD_EVENT_TOMBSTONED,
    CARD_EVENT_WRITTEN,
    MemoryCard,
    MemoryCardDraft,
    MemoryCardEvent,
    MemoryCardKind,
    MemoryCardState,
)
from runtime.app.memory.errors import MemoryInvalidInput, MemoryPinnedBudgetExceeded
from runtime.app.memory.l0 import MemoryL0Layout


class CardFactory:
    def make_draft(self, **overrides) -> MemoryCardDraft:
        ref = str(uuid4())
        data = {
            "key": "goal/main",
            "kind": "goal",
            "value": "验证低温电解液添加剂配比",
            "refs": [ref],
            "tags": ["电解液", "issue-230"],
            "pinned": True,
            "idempotency_key": None,
        }
        data.update(overrides)
        return MemoryCardDraft.parse(**data)

    def make_card(
        self,
        draft: MemoryCardDraft | None = None,
        *,
        version: int = 1,
        key: str | None = None,
    ) -> MemoryCard:
        draft = draft or self.make_draft()
        if key is not None:
            draft = self.make_draft(key=key, refs=list(draft.refs))
        return MemoryCard.active_from_draft(
            draft=draft,
            card_id=uuid4(),
            tenant_id=uuid4(),
            session_id=uuid4(),
            version=version,
            author_user_id=uuid4(),
            actor_kind="main_assistant",
            actor_id="main",
            actor_role="member",
            created_at=datetime(2026, 1, 2, tzinfo=UTC),
        )


CARD_FACTORY = CardFactory()


class TestMemoryCardDraft:
    def test_parse_normalizes_and_hashes_canonical_content(self) -> None:
        ref = uuid4()
        draft = MemoryCardDraft.parse(
            key="goal/main",
            kind="goal",
            value="验证低温电解液添加剂配比",
            refs=[str(ref).upper()],
            tags=["a", "a", "b"],
            pinned=True,
            idempotency_key="op-1",
        )
        assert draft.kind is MemoryCardKind.GOAL
        assert draft.refs == (str(ref),)
        assert draft.tags == ("a", "b")
        expected = hashlib.sha256(
            json.dumps(
                {
                    "key": "goal/main",
                    "kind": "goal",
                    "value": "验证低温电解液添加剂配比",
                    "refs": [str(ref)],
                    "tags": ["a", "b"],
                    "pinned": True,
                },
                sort_keys=True,
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        assert draft.content_sha256() == expected

    def test_same_content_has_same_hash_and_pinned_changes_hash(self) -> None:
        ref = str(uuid4())
        base = MemoryCardDraft.parse(
            key="k", kind="note", value="v", refs=[ref], tags=[], pinned=False
        )
        same = MemoryCardDraft.parse(
            key="k", kind="note", value="v", refs=[ref], tags=[], pinned=False
        )
        pinned = MemoryCardDraft.parse(
            key="k", kind="note", value="v", refs=[ref], tags=[], pinned=True
        )
        assert base.content_sha256() == same.content_sha256()
        assert base.content_sha256() != pinned.content_sha256()

    @pytest.mark.parametrize(
        ("overrides", "message"),
        [
            ({"refs": []}, "refs"),
            ({"refs": ["not-a-uuid"]}, "UUID"),
            ({"kind": "unknown"}, "kind"),
            ({"key": " has space"}, "key"),
            ({"key": ""}, "key"),
            ({"value": "   "}, "value"),
            ({"pinned": "yes"}, "pinned"),
        ],
    )
    def test_rejects_invalid_draft_fields(self, overrides: dict, message: str) -> None:
        with pytest.raises(MemoryInvalidInput) as excinfo:
            CARD_FACTORY.make_draft(**overrides)
        assert message in excinfo.value.message

    def test_rejects_duplicate_refs(self) -> None:
        ref = str(uuid4())
        with pytest.raises(MemoryInvalidInput, match="重复"):
            CARD_FACTORY.make_draft(refs=[ref, ref])

    def test_search_document_contains_key_kind_value_and_tags(self) -> None:
        draft = CARD_FACTORY.make_draft(tags=["alpha", "beta"])
        document = draft.search_document()
        assert "goal/main" in document
        assert "goal" in document
        assert "验证低温电解液添加剂配比" in document
        assert "alpha beta" in document


class TestMemoryCard:
    def test_tombstone_preserves_refs_and_masks_value(self) -> None:
        target = CARD_FACTORY.make_card(CARD_FACTORY.make_draft())
        tombstone = MemoryCard.tombstone_from(
            target=target,
            card_id=uuid4(),
            version=2,
            author_user_id=target.author_user_id,
            actor_kind=target.actor_kind,
            actor_id=target.actor_id,
            actor_role=target.actor_role,
            idempotency_key="forget-1",
            created_at=datetime(2026, 1, 3, tzinfo=UTC),
        )
        assert tombstone.state is MemoryCardState.TOMBSTONED
        assert tombstone.pinned is False
        assert tombstone.value == ""
        assert tombstone.refs == target.refs
        assert tombstone.version == 2
        assert tombstone.content_sha256 == MemoryCard.tombstone_sha256(
            target.key, target.refs
        )
        payload = tombstone.to_dict()
        assert payload["value"] is None
        assert payload["state"] == "tombstoned"
        assert payload["refs"] == list(target.refs)

    def test_events_carry_card_identity_and_actor(self) -> None:
        card = CARD_FACTORY.make_card(CARD_FACTORY.make_draft())
        written = MemoryCardEvent.written(card, superseded_card_id=None)
        assert written.type == CARD_EVENT_WRITTEN
        assert written.revision_id == card.card_id
        data = written.to_dict()
        assert data["session_id"] == str(card.session_id)
        assert data["data"]["key"] == card.key
        assert data["memory_actor_id"] == "main"
        assert data["actor_id"] == str(card.author_user_id)
        tombstone = MemoryCard.tombstone_from(
            target=card,
            card_id=uuid4(),
            version=2,
            author_user_id=card.author_user_id,
            actor_kind=card.actor_kind,
            actor_id=card.actor_id,
            actor_role=card.actor_role,
            idempotency_key=None,
            created_at=datetime(2026, 1, 3, tzinfo=UTC),
        )
        forgotten = MemoryCardEvent.tombstoned(tombstone, forgotten_card_id=card.card_id)
        assert forgotten.type == CARD_EVENT_TOMBSTONED
        assert forgotten.to_dict()["data"]["forgotten_card_id"] == str(card.card_id)


class TestMemoryL0Layout:
    def test_orders_cards_by_kind_order_then_key_and_skips_inactive_or_unpinned(self) -> None:
        layout = MemoryL0Layout(max_tokens=2000)
        goal_b = CARD_FACTORY.make_card(
            CARD_FACTORY.make_draft(key="goal/b", kind="goal"), key="goal/b"
        )
        goal_a = CARD_FACTORY.make_card(
            CARD_FACTORY.make_draft(key="goal/a", kind="goal"), key="goal/a"
        )
        note = CARD_FACTORY.make_card(
            CARD_FACTORY.make_draft(key="note/z", kind="note"), key="note/z"
        )
        hotspot = CARD_FACTORY.make_card(
            CARD_FACTORY.make_draft(key="hotspot/x", kind="hotspot"), key="hotspot/x"
        )
        unpinned = MemoryCard.active_from_draft(
            draft=CARD_FACTORY.make_draft(key="goal/unpinned", kind="goal", pinned=False),
            card_id=uuid4(),
            tenant_id=uuid4(),
            session_id=uuid4(),
            version=1,
            author_user_id=uuid4(),
            actor_kind="main_assistant",
            actor_id="main",
            actor_role="member",
            created_at=datetime(2026, 1, 2, tzinfo=UTC),
        )
        superseded = MemoryCard(
            **{
                **goal_a.__dict__,
                "state": MemoryCardState.SUPERSEDED,
                "superseded_by": uuid4(),
                "valid_to": datetime(2026, 1, 3, tzinfo=UTC),
            }
        )
        ordered = layout.ordered(
            [note, hotspot, goal_b, goal_a, unpinned, superseded]
        )
        assert [card.key for card in ordered] == ["goal/a", "goal/b", "hotspot/x", "note/z"]

    def test_render_contains_readonly_header_refs_and_provenance(self) -> None:
        layout = MemoryL0Layout(max_tokens=2000)
        card = CARD_FACTORY.make_card(CARD_FACTORY.make_draft(value="目标：降低界面阻抗"))
        rendered = layout.render([card])
        assert rendered.startswith("<memory_l0 ")
        assert rendered.endswith("</memory_l0>")
        assert "只读自动注入" in rendered
        assert "Agent 摘要非原始事实" in rendered
        assert 'source="agent_summary"' in rendered
        assert 'readonly="true"' in rendered
        assert f"refs=[{card.refs[0]}]" in rendered
        assert f'key="{card.key}"' in rendered
        assert "目标：降低界面阻抗" in rendered
        assert 'version="' in rendered and "snapshot=" in rendered
        assert layout.render([]) == ""

    def test_snapshot_is_stable_regardless_of_input_order(self) -> None:
        layout = MemoryL0Layout(max_tokens=2000)
        first = CARD_FACTORY.make_card(CARD_FACTORY.make_draft(key="a", kind="goal"), key="a")
        second = CARD_FACTORY.make_card(CARD_FACTORY.make_draft(key="b", kind="note"), key="b")
        assert layout.snapshot_sha256([first, second]) == layout.snapshot_sha256(
            [second, first]
        )
        assert layout.render([first, second]) == layout.render([second, first])

    def test_budget_rejects_when_pinned_total_exceeds_limit(self) -> None:
        budget = ContextBudget()
        layout = MemoryL0Layout(max_tokens=30, estimator=budget)
        card = CARD_FACTORY.make_card(CARD_FACTORY.make_draft(value="长" * 500))
        with pytest.raises(MemoryPinnedBudgetExceeded) as excinfo:
            layout.ensure_within_budget([card])
        payload = excinfo.value.payload()
        assert payload["error"]["code"] == "PINNED_BUDGET_EXCEEDED"
        assert payload["error"]["details"]["token_budget"] == 30
        assert payload["error"]["details"]["estimated_tokens"] > 30
        assert "2000" not in payload["error"]["message"] or "30" in payload["error"]["message"]

    def test_budget_accepts_when_within_limit(self) -> None:
        layout = MemoryL0Layout(max_tokens=2000)
        card = CARD_FACTORY.make_card(CARD_FACTORY.make_draft(value="短目标"))
        layout.ensure_within_budget([card])
