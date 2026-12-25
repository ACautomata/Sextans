from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID

from runtime_app.gate.idempotency import ResumeReceipt
from runtime_app.operations import Operation, OperationStoreGateway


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
        method = getattr(self._operations, "find_resume", None)
        if method is not None:
            return self._receipt(await method(session_id, interrupt_id, actor_id))
        for operation in await self._operations.terminal_operations():
            receipt = self._receipt(operation)
            if (
                receipt is not None
                and operation.session_id == UUID(session_id)
                and receipt.interrupt_id == interrupt_id
                and receipt.actor_id == actor_id
            ):
                return receipt
        return None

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
                },
                run_id=receipt.run_id,
                actor_kind="teammate" if receipt.actor_id != "main" else "main_assistant",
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
