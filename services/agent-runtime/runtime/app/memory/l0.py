from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from typing import Any, Protocol
from uuid import UUID

from runtime.app.context import ContextBudget
from runtime.app.memory.card import (
    CARD_PROVENANCE,
    L0_KIND_ORDER,
    MemoryCard,
    MemoryCardState,
)
from runtime.app.memory.errors import MemoryInvalidInput, MemoryPinnedBudgetExceeded
from runtime.app.memory.repository import MemoryCardRepository

DEFAULT_L0_TOKEN_BUDGET = 2000
L0_HEADER = (
    "只读自动注入，Agent 摘要非原始事实；核对事实请用 memory_search / memory_read "
    "查阅原始记录。"
)


class MemoryL0Layout:
    """Deterministic ordering, rendering and token budget for pinned L0 cards."""

    def __init__(
        self,
        *,
        max_tokens: int = DEFAULT_L0_TOKEN_BUDGET,
        estimator: ContextBudget | None = None,
    ) -> None:
        if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens <= 0:
            raise MemoryInvalidInput(
                "pinned 卡片 L0 预算必须是正整数", details={"max_tokens": max_tokens}
            )
        self._max_tokens = max_tokens
        self._estimator = estimator if estimator is not None else ContextBudget()

    @property
    def max_tokens(self) -> int:
        return self._max_tokens

    def ordered(self, cards: Sequence[MemoryCard]) -> list[MemoryCard]:
        order = {kind: index for index, kind in enumerate(L0_KIND_ORDER)}
        selected = [
            card
            for card in cards
            if card.pinned and card.state is MemoryCardState.ACTIVE
        ]
        return sorted(selected, key=lambda card: (order[card.kind.value], card.key))

    def snapshot_sha256(self, cards: Sequence[MemoryCard]) -> str:
        ordered = self.ordered(cards)
        canonical = json.dumps(
            [
                {
                    "card_id": str(card.card_id),
                    "key": card.key,
                    "version": card.version,
                    "content_sha256": card.content_sha256,
                }
                for card in ordered
            ],
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def render(self, cards: Sequence[MemoryCard]) -> str:
        ordered = self.ordered(cards)
        if not ordered:
            return ""
        snapshot = self.snapshot_sha256(ordered)
        lines = [
            (
                f'<memory_l0 version="{snapshot[:16]}" snapshot="{snapshot}" '
                f'source="{CARD_PROVENANCE}" readonly="true">'
            ),
            L0_HEADER,
        ]
        for card in ordered:
            refs = ", ".join(card.refs)
            lines.append(
                f'- kind={card.kind.value} key="{card.key}" version={card.version} '
                f'pinned=true refs=[{refs}]'
            )
            lines.append(card.value)
        lines.append("</memory_l0>")
        return "\n".join(lines)

    def estimate_tokens(self, cards: Sequence[MemoryCard]) -> int:
        rendered = self.render(cards)
        if not rendered:
            return 0
        return self._estimator.estimate_text(rendered)

    def ensure_within_budget(self, cards: Sequence[MemoryCard]) -> None:
        estimated = self.estimate_tokens(cards)
        if estimated <= self._max_tokens:
            return
        ordered = self.ordered(cards)
        details: dict[str, Any] = {
            "token_budget": self._max_tokens,
            "estimated_tokens": estimated,
            "pinned_cards": [card.key for card in ordered],
        }
        raise MemoryPinnedBudgetExceeded(
            (
                f"pinned 记忆卡片总量约 {estimated} tokens，超过 L0 预算 "
                f"{self._max_tokens} tokens；请缩短正文、把不常用的卡片改为 "
                "pinned=false，或用 memory_forget 墓碑化旧卡片后重试"
            ),
            details=details,
        )


class MemoryL0Source(Protocol):
    """Renders the current active pinned memory-card L0 block for one session."""

    async def render(self, *, tenant_id: UUID, session_id: UUID) -> str | None: ...


class MemoryL0Reader:
    """Reads active pinned cards and renders the stable L0 block for one session."""

    def __init__(self, cards: MemoryCardRepository, layout: MemoryL0Layout) -> None:
        self._cards = cards
        self._layout = layout

    async def render(self, *, tenant_id: UUID, session_id: UUID) -> str | None:
        cards = await self._cards.pinned_cards(
            tenant_id=tenant_id, session_id=session_id
        )
        return self._layout.render(cards) or None
