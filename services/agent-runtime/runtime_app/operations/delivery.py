from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
from sextans_common import InternalToken
from sextans_contracts import ActorKind, EventActor, EventEnvelope

from runtime_app.operations.model import Operation
from runtime_app.operations.repository import OperationStoreGateway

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
            actor=EventActor(kind=operation.actor_kind, id=operation.actor_id),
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
            session_id=str(operation.session_id),
            request_id=event_id,
            scope="research_task:event",
            actor_kind=operation.actor_kind,
            actor_id=operation.actor_id,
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


class DurableOperationDelivery:
    """Delivers terminal results exactly once to durable intake, with retryable claims."""

    def __init__(self, operations: Any, publisher: HttpOperationEventPublisher) -> None:
        self._operations = OperationStoreGateway(operations)
        self._publisher = publisher

    async def publish(self, operation: Operation, **details: Any) -> bool:
        terminal = details.get("status") or operation.status
        event_id = details.get("event_id", f"completion:{operation.operation_id}")
        if terminal == "indeterminate":
            # Unknown outcomes are explainable terminal failures to the waiting
            # run: never silently mark them delivered without an event, and
            # never claim success for a tool whose side effect is unknown.
            terminal = "failed"
            details.setdefault("status", "failed")
            details.setdefault("error", operation.unknown_outcome_error())
        if terminal in {"completed", "failed"}:
            saved = await self._operations.get_async(operation.operation_id)
            terminal_result = replace(
                saved or operation,
                status=terminal,
                output=details.get("output", operation.output),
                error=details.get("error", operation.error),
            )
            if saved is None:
                saved = await self._operations.start(terminal_result)
            if not saved.terminal or saved.status == "indeterminate":
                await self._operations.complete(terminal_result, event_id)
                saved = await self._operations.get_async(operation.operation_id)
            if saved is not None:
                operation = saved
                for key in ("status", "output", "error"):
                    details.pop(key, None)
        receipt_id = f"delivery:{operation.operation_id}:{uuid4().hex}"
        if not await self._operations.claim_delivery(operation.operation_id, receipt_id):
            return False
        try:
            await self._publisher.publish(operation, **details)
        except BaseException:
            await self._operations.release_delivery(receipt_id)
            raise
        await self._operations.mark_delivery(
            receipt_id, details.get("event_id", f"completion:{operation.operation_id}")
        )
        return True

    async def recover(self, checkpoints: Any) -> int:
        delivered = 0
        for operation in await self._operations.terminal_operations():
            snapshot = await checkpoints.checkpoint_for(
                operation.session_id,
                operation.actor_id if ActorKind.is_teammate(operation.actor_kind) else None,
            )
            waits = snapshot.values.get("pending_waits", [])
            if not any(item["operation_id"] == operation.operation_id for item in waits):
                continue
            try:
                published = await self.publish(
                    operation,
                    tenant_id=str(snapshot.values["tenant_id"]),
                    user_id=str(snapshot.values["user_id"]),
                    event_id=f"completion:{operation.operation_id}",
                )
            except Exception:
                logger.exception("failed to recover operation %s", operation.operation_id)
                continue
            delivered += int(published)
        return delivered


class DeterministicOperation:
    """Explicit demo tool; delayed delivery belongs to the outer adapter."""

    def __init__(
        self, publisher: Any, delay_seconds: float = 0.05, tool_name: str = "compute_properties"
    ) -> None:
        self._publisher = publisher
        self._delay_seconds = delay_seconds
        self._tool_name = tool_name
        self._tasks: set[asyncio.Task[None]] = set()

    async def invoke(self, args: dict[str, Any], context: Any) -> dict[str, Any]:
        operation_id = f"demo-{context.tool_call_id}"
        operation = Operation(
            operation_id=operation_id,
            session_id=UUID(context.session_id),
            tool_call_id=context.tool_call_id,
            tool_name=self._tool_name,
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
            output: dict[str, Any] = {"ok": True, "answer": 42}
            if self._tool_name == "compute_properties":
                output["smiles"] = args.get("smiles", [])
            elif self._tool_name == "get_compound":
                output["compound_id"] = args.get("compound_id", "")
            await self._publisher.publish(
                operation,
                tenant_id=context.tenant_id,
                user_id=context.user_id,
                event_id=f"completion:{operation.operation_id}",
                status="failed" if failed else "completed",
                output=None if failed else output,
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
