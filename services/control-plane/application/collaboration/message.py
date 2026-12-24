from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import NAMESPACE_URL, uuid5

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
    def create(cls, scope, actor_id: str, request: SendTeamMessageInput) -> CollaborationMessage:
        return cls(
            id=str(uuid5(
                NAMESPACE_URL,
                f"sextans:team-message:{scope.research_task_id}:{actor_id}:{request.idempotency_key}",
            )),
            sender_actor_id=actor_id,
            recipient_actor_id=request.recipient_actor_id,
            content=request.content,
            causal_id=request.causal_id,
            correlation_id=request.correlation_id,
        )

    @property
    def occurred_at(self) -> datetime:
        return datetime.now(UTC)
