from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from sextans_common import Uuid7
from sextans_contracts import SendTeamMessageInput


@dataclass(frozen=True)
class CollaborationMessage:
    id: str
    sender_actor_id: str
    recipient_actor_id: str
    content: str
    causal_id: str | None
    correlation_id: str

    @classmethod
    def create(cls, actor_id: str, request: SendTeamMessageInput) -> CollaborationMessage:
        return cls(
            id=str(Uuid7.new()),
            sender_actor_id=actor_id,
            recipient_actor_id=request.recipient_actor_id,
            content=request.content,
            causal_id=request.causal_id,
            correlation_id=request.correlation_id,
        )

    @property
    def occurred_at(self) -> datetime:
        return datetime.now(UTC)
