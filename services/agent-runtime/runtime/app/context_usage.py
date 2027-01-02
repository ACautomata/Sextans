from __future__ import annotations

import logging

import httpx
from sextans.common import InternalToken

logger = logging.getLogger(__name__)

DEFAULT_CONTEXT_USAGE_TIMEOUT_SECONDS = 2.0


class HttpContextUsageReporter:
    """Reports one pre-model-call 上下文用量 estimate to the control plane.

    Reporting is best-effort observability: any transport or status failure is
    logged as a warning and never blocks the model call.
    """

    SCOPE = "runtime:context-usage"

    def __init__(
        self,
        base_url: str,
        secret: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_seconds: float = DEFAULT_CONTEXT_USAGE_TIMEOUT_SECONDS,
    ) -> None:
        self._base_url = base_url
        self._secret = secret
        self._transport = transport
        self._timeout_seconds = timeout_seconds

    async def report(
        self,
        *,
        tenant_id: str,
        user_id: str,
        session_id: str,
        request_id: str,
        actor_kind: str,
        actor_id: str,
        tokens: int,
        input_budget_tokens: int,
    ) -> None:
        if not tenant_id or not user_id or not session_id:
            logger.warning(
                "context usage report skipped: missing session identity for session %s",
                session_id or "<unknown>",
            )
            return
        token = InternalToken.issue(
            secret=self._secret,
            tenant_id=tenant_id,
            user_id=user_id,
            request_id=request_id,
            scope=self.SCOPE,
            session_id=session_id,
            actor_kind=actor_kind,
            actor_id=actor_id,
        )
        try:
            async with httpx.AsyncClient(
                base_url=self._base_url,
                transport=self._transport,
                timeout=httpx.Timeout(self._timeout_seconds),
            ) as client:
                response = await client.post(
                    f"/internal/research-tasks/{session_id}/context-usage",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"tokens": tokens, "input_budget_tokens": input_budget_tokens},
                )
            response.raise_for_status()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning(
                "context usage report failed for session %s: %s", session_id, exc
            )
