from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
from sextans.common import InternalToken
from sextans.contracts import EventActor, EventEnvelope

from numerics.application.solving.model import VALID_ACTOR_KINDS, CompletionEvent


class CompletionPublishError(Exception):
    """Raised when control plane intake has not confirmed the completion event."""


class ControlPlaneEventPublisher:
    """Posts completion envelopes to control plane internal intake with InternalToken."""

    def __init__(
        self,
        base_url: str,
        secret: str,
        timeout_seconds: float = 10.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._secret = secret
        self._timeout_seconds = timeout_seconds
        self._client = client

    async def publish(self, event: CompletionEvent) -> None:
        url = (
            f"{self._base_url}/internal/research-tasks/"
            f"{event.session_id}/events"
        )
        body = self._envelope(event).model_dump(mode="json")
        headers = {"Authorization": f"Bearer {self._token(event)}"}
        if self._client is not None:
            response = await self._client.post(url, json=body, headers=headers)
        else:
            async with httpx.AsyncClient(timeout=self._timeout_seconds) as client:
                response = await client.post(url, json=body, headers=headers)
        if not (200 <= response.status_code < 300):
            raise CompletionPublishError(
                f"control plane intake returned {response.status_code}: "
                f"{response.text[:300]}"
            )

    def _token(self, event: CompletionEvent) -> str:
        return InternalToken.issue(
            secret=self._secret,
            tenant_id=event.tenant_id,
            user_id=event.user_id,
            request_id=str(event.event_id),
            scope="research_task:event",
            ttl_seconds=120,
            actor_kind=event.actor_kind,
            actor_id=event.actor_id,
            session_id=str(event.session_id),
        )

    @staticmethod
    def _envelope(event: CompletionEvent) -> EventEnvelope:
        actor_kind = (
            event.actor_kind if event.actor_kind in VALID_ACTOR_KINDS else "main_assistant"
        )
        payload: dict[str, Any] = {
            "operation_id": event.operation_id,
            "tool_call_id": event.tool_call_id,
            "tool_name": "solve_model",
            "run_id": event.run_id,
            "output": event.output,
            "error": event.error,
        }
        return EventEnvelope(
            event_id=str(event.event_id),
            research_task_id=UUID(str(event.session_id)),
            actor=EventActor(kind=actor_kind, id=event.actor_id),
            sequence=1,
            causal_id=str(event.run_id),
            correlation_id=event.tool_call_id or event.operation_id,
            occurred_at=datetime.now(UTC),
            type=event.event_type,
            payload=payload,
        )
