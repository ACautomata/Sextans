"""Read-only memory card listing for the control-plane context panel."""

from __future__ import annotations

from uuid import UUID

from sextans.contracts import MemoryCardListOutput, MemoryCardView

from runtime.app.memory.card import L0_KIND_ORDER, MemoryCard
from runtime.app.memory.repository import MemoryCardRepository


class MemoryCardPanel:
    """Lists the active memory cards of one session, pinned cards first."""

    def __init__(self, cards: MemoryCardRepository) -> None:
        self._cards = cards

    async def list_cards(
        self, *, tenant_id: UUID, session_id: UUID
    ) -> MemoryCardListOutput:
        cards = await self._cards.active_cards(
            tenant_id=tenant_id, session_id=session_id
        )
        ordered = sorted(
            cards,
            key=lambda card: (
                not card.pinned,
                L0_KIND_ORDER.index(card.kind.value),
                card.key,
            ),
        )
        return MemoryCardListOutput(
            session_id=session_id, cards=[self._view(card) for card in ordered]
        )

    @staticmethod
    def _view(card: MemoryCard) -> MemoryCardView:
        return MemoryCardView.model_validate(
            {
                **card.to_dict(),
                "tenant_id": str(card.tenant_id),
                "session_id": str(card.session_id),
            }
        )
