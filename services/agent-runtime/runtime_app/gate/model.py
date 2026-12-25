from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any


class InterruptNotPending(Exception):
    """Raised when a resume arrives for a session that is not waiting on that gate."""


@dataclass(frozen=True)
class GateReviewItem:
    tool_call_id: str
    tool_name: str
    mcp_server: str
    args: dict[str, Any]
    reason: str

    def to_payload(self) -> dict[str, Any]:
        return {
            "tool_call_id": self.tool_call_id,
            "tool_name": self.tool_name,
            "mcp_server": self.mcp_server,
            "input": self.args,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class PendingGate:
    interrupt_id: str
    reviews: tuple[GateReviewItem, ...]

    @classmethod
    def build(
        cls,
        session_id: str,
        reviews: Sequence[GateReviewItem],
        *,
        actor_kind: str = "main_assistant",
        actor_id: str = "main",
        run_id: str = "",
        user_id: str = "",
        tenant_id: str = "",
    ) -> PendingGate:
        raw = "|".join(
            [
                session_id,
                tenant_id,
                user_id,
                actor_kind,
                actor_id,
                run_id,
                *(item.tool_call_id for item in reviews),
            ]
        )
        digest = hashlib.sha256(raw.encode()).hexdigest()[:16]
        return cls(interrupt_id=f"gate-{digest}", reviews=tuple(reviews))

    def to_payload(self) -> dict[str, Any]:
        return {
            "interrupt_id": self.interrupt_id,
            "reviews": [item.to_payload() for item in self.reviews],
        }
