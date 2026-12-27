from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID

from sextans.contracts import ActorKind

from runtime.app.gate.idempotency import ResumeReceipt
from runtime.app.operations import Operation, OperationStoreGateway


class OperationResumeReceiptStore:
    """Durable human-decision receipts sharing the MCP operation database."""

    def __init__(self, operations: Any) -> None:
        self._operations = OperationStoreGateway(operations)
        self._lock = asyncio.Lock()

    @staticmethod
    def _key(session_id: str, key: str, actor_id: str = "main") -> str:
        return f"resume:{session_id}:{actor_id}:{key}"

    @staticmethod
    def _receipt(operation: Operation | None) -> ResumeReceipt | None:
        if operation is None or operation.output is None:
            return None
        output = operation.output
        return ResumeReceipt(
            run_id=str(output["run_id"]),
            interrupt_id=str(output["interrupt_id"]),
            actor_id=str(output.get("actor_id", "main")),
            fingerprint=output.get("fingerprint"),
            attempt_id=output.get("attempt_id"),
        )

    async def get(self, session_id: str, key: str, actor_id: str = "main") -> ResumeReceipt | None:
        operation = await self._operations.get_by_tool_call_async(
            self._key(session_id, key, actor_id), session_id=session_id, actor_id=actor_id
        )
        if operation is None and actor_id == "main":
            # Main receipts written before actor scoping used a two-component key.
            operation = await self._operations.get_by_tool_call_async(
                f"resume:{session_id}:{key}", session_id=session_id, actor_id=actor_id
            )
        return self._receipt(operation)

    async def get_by_interrupt(
        self, session_id: str, interrupt_id: str, actor_id: str = "main"
    ) -> ResumeReceipt | None:
        return self._receipt(
            await self._operations.find_resume(session_id, interrupt_id, actor_id)
        )

    async def put_if_absent(
        self, session_id: str, key: str, receipt: ResumeReceipt
    ) -> ResumeReceipt:
        async with self._lock:
            existing = await self.get(session_id, key, receipt.actor_id)
            if existing is not None:
                return existing
            existing = await self.get_by_interrupt(
                session_id, receipt.interrupt_id, receipt.actor_id
            )
            if existing is not None:
                return existing
            operation = Operation(
                operation_id=self._key(session_id, key, receipt.actor_id),
                session_id=UUID(session_id),
                tool_call_id=self._key(session_id, key, receipt.actor_id),
                tool_name="human_confirmation",
                correlation_id=receipt.interrupt_id,
                idempotency_key=self._key(session_id, key, receipt.actor_id),
                status="completed",
                output={
                    "run_id": receipt.run_id,
                    "interrupt_id": receipt.interrupt_id,
                    "actor_id": receipt.actor_id,
                    "fingerprint": receipt.fingerprint,
                    "attempt_id": receipt.attempt_id,
                },
                run_id=receipt.run_id,
                actor_kind=(
                    ActorKind.TEAMMATE
                    if receipt.actor_id != "main"
                    else ActorKind.MAIN_ASSISTANT
                ),
                actor_id=receipt.actor_id,
            )
            saved = await self._operations.start(operation)
            return self._receipt(saved) or receipt

    async def discard(self, session_id: str, key: str, actor_id: str = "main") -> None:
        operation = await self._operations.get_by_tool_call_async(
            self._key(session_id, key, actor_id), session_id=session_id, actor_id=actor_id
        )
        if operation is None and actor_id == "main":
            operation = await self._operations.get_by_tool_call_async(
                f"resume:{session_id}:{key}", session_id=session_id, actor_id=actor_id
            )
        if operation is not None:
            await self._operations.retire(operation.operation_id)
