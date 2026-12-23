from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
from sextans_common import InternalToken
from sextans_contracts import EventActor, EventEnvelope

from runtime_app.operations import Operation

logger = logging.getLogger(__name__)


class HttpOperationEventPublisher:
    """Delivers operation facts to the control plane's durable event intake."""

    def __init__(
        self,
        base_url: str,
        secret: str,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._secret = secret
        self._client = client
        self._owned_client: httpx.AsyncClient | None = None

    async def publish(
        self,
        operation: Operation,
        *,
        tenant_id: str,
        user_id: str,
        event_id: str,
        status: str | None = None,
        output: dict[str, Any] | None = None,
        error: dict[str, Any] | None = None,
    ) -> None:
        terminal = status or operation.status
        if terminal not in {"completed", "failed"}:
            return
        event = EventEnvelope(
            event_id=event_id,
            research_task_id=operation.session_id,
            actor=EventActor(kind="mcp", id="properties"),
            sequence=1,
            causal_id=operation.run_id,
            correlation_id=operation.correlation_id,
            occurred_at=datetime.now(UTC),
            type=f"mcp.operation.{terminal}",
            payload={
                "operation_id": operation.operation_id,
                "tool_call_id": operation.tool_call_id,
                "tool_name": operation.tool_name,
                "run_id": operation.run_id,
                "output": output if output is not None else operation.output,
                "error": error if error is not None else operation.error,
            },
        )
        token = InternalToken.issue(
            secret=self._secret,
            tenant_id=tenant_id,
            user_id=user_id,
            request_id=event_id,
            scope="research_task:event",
        )
        client = self._client or self._owned_client
        if client is None:
            client = self._owned_client = httpx.AsyncClient(timeout=10.0)
        response = await client.post(
            f"{self._base_url}/internal/research-tasks/{operation.session_id}/events",
            json=event.model_dump(mode="json"),
            headers={"Authorization": f"Bearer {token}"},
        )
        response.raise_for_status()

    async def aclose(self) -> None:
        if self._owned_client is not None:
            await self._owned_client.aclose()
            self._owned_client = None


class DeterministicOperation:
    """Explicit demo tool; delayed delivery belongs to the outer adapter."""

    def __init__(self, publisher: HttpOperationEventPublisher, delay_seconds: float = 0.05) -> None:
        self._publisher = publisher
        self._delay_seconds = delay_seconds
        self._tasks: set[asyncio.Task[None]] = set()

    async def invoke(self, args: dict[str, Any], context: Any) -> dict[str, Any]:
        operation_id = f"demo-{context.tool_call_id}"
        operation = Operation(
            operation_id=operation_id,
            session_id=UUID(context.session_id),
            tool_call_id=context.tool_call_id,
            tool_name="compute_properties",
            correlation_id=context.tool_call_id,
            idempotency_key=context.tool_call_id,
            status="pending",
            run_id=context.request_id,
        )
        task = asyncio.create_task(self._complete_later(operation, args, context))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return {
            "ok": True,
            "pending": True,
            "operation_id": operation_id,
            "correlation_id": context.tool_call_id,
            "idempotency_key": context.tool_call_id,
        }

    async def _complete_later(
        self, operation: Operation, args: dict[str, Any], context: Any
    ) -> None:
        try:
            await asyncio.sleep(self._delay_seconds)
            failed = bool(args.get("fail"))
            await self._publisher.publish(
                operation,
                tenant_id=context.tenant_id,
                user_id=context.user_id,
                event_id=f"completion:{operation.operation_id}",
                status="failed" if failed else "completed",
                output=None
                if failed
                else {"ok": True, "answer": 42, "smiles": args.get("smiles", [])},
                error={
                    "code": "DETERMINISTIC_FAILURE",
                    "message": "确定性异步核验失败",
                    "retryable": False,
                }
                if failed
                else None,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("failed to deliver deterministic operation %s", operation.operation_id)

    async def aclose(self) -> None:
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
