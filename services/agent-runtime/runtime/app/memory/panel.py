"""Read-only memory card listing for the control-plane context panel."""

from __future__ import annotations

from uuid import UUID

from sextans.contracts import MemoryCardListOutput, MemoryCardView

from runtime.app.memory.authorization import TaskAccessReader
from runtime.app.memory.card import L0_KIND_ORDER, MemoryCard
from runtime.app.memory.errors import MemoryForbidden
from runtime.app.memory.repository import MemoryCardRepository


class MemoryCardPanel:
    """Lists the active memory cards of one task owned by the token user."""

    def __init__(self, cards: MemoryCardRepository, task_access: TaskAccessReader) -> None:
        self._cards = cards
        self._task_access = task_access

    async def list_cards(
        self, *, tenant_id: UUID, session_id: UUID, user_id: UUID
    ) -> MemoryCardListOutput:
        task = await self._task_access.load(tenant_id=tenant_id, session_id=session_id)
        if task is not None and task.owner_id != user_id:
            raise MemoryForbidden("记忆卡片只能由研发任务所属用户读取")
        if task is None:
            return MemoryCardListOutput(session_id=session_id, cards=[])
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
