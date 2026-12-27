from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any
from uuid import UUID

from sextans.contracts import ActorKind

from runtime.app.gate.idempotency import ResumeInProgress, ResumeReceipt
from runtime.app.operations import Operation, OperationStoreGateway


class OperationResumeReceiptStore:
    """Durable human-decision receipts sharing the MCP operation database."""

    def __init__(self, operations: Any) -> None:
        self._operations = OperationStoreGateway(operations)
        self._lock = asyncio.Lock()

    @staticmethod
    def _scoped_keys(session_id: str, key: str, actor_id: str) -> tuple[str, str]:
        # A version before the session UUID cannot be part of any legacy key.
        suffix = f"{session_id}:{actor_id}:{key}"
        return f"resume:v2:{suffix}", f"resume:{suffix}"

    @staticmethod
    def _receipt(operation: Operation | None) -> ResumeReceipt | None:
        if operation is None or operation.tool_name != "human_confirmation" or not operation.output:
            return None
        output = operation.output
        return ResumeReceipt(
            run_id=str(output["run_id"]),
            interrupt_id=str(output["interrupt_id"]),
            actor_id=str(output.get("actor_id", "main")),
            fingerprint=output.get("fingerprint"),
            attempt_id=output.get("attempt_id"),
            reserved_at=output.get("reserved_at") if operation.status == "pending" else None,
        )

    async def get(self, session_id: str, key: str, actor_id: str = "main") -> ResumeReceipt | None:
        # The original unscoped format has no actor in its payload. Checking
        # that marker prevents "main:k" from aliasing the scoped key "k".
        for scoped in self._scoped_keys(session_id, key, actor_id):
            operation = await self._operations.get_by_tool_call_async(
                scoped, session_id=session_id, actor_id=actor_id
            )
            if operation and "actor_id" in (operation.output or {}):
                return self._receipt(operation)
        if actor_id == "main":
            operation = await self._operations.get_by_tool_call_async(
                f"resume:{session_id}:{key}", session_id=session_id, actor_id=actor_id
            )
            if operation and "actor_id" not in (operation.output or {}):
                return self._receipt(operation)
        return None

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
            request_key, _ = self._scoped_keys(session_id, key, receipt.actor_id)
            operation = Operation(
                operation_id=(
                    f"resume:attempt:{receipt.attempt_id}"
                    if receipt.attempt_id
                    else request_key
                ),
                session_id=UUID(session_id),
                tool_call_id=request_key,
                tool_name="human_confirmation",
                correlation_id=receipt.interrupt_id,
                # The two scoped unique indexes arbitrate both the request key
                # and the gate, including requests from other runtime processes.
                idempotency_key=f"resume:gate:{receipt.interrupt_id}",
                status="pending" if receipt.reserved_at is not None else "completed",
                output={
                    "run_id": receipt.run_id,
                    "interrupt_id": receipt.interrupt_id,
                    "actor_id": receipt.actor_id,
                    "fingerprint": receipt.fingerprint,
                    "attempt_id": receipt.attempt_id,
                    "reserved_at": receipt.reserved_at,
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

    async def launch(self, session_id: str, key: str, actor_id: str, attempt_id: str) -> None:
        operation = await self._operations.get_async(f"resume:attempt:{attempt_id}")
        if (
            operation is None
            or operation.tool_call_id not in self._scoped_keys(session_id, key, actor_id)
            or operation.status != "pending"
        ):
            raise ResumeInProgress(key)
        launched = replace(operation, status="completed")
        try:
            won = await self._operations.complete(launched, event_id=operation.operation_id)
        except Exception:
            # COMMIT may have succeeded before its acknowledgement was lost.
            # Only the owner of this exact attempt can continue to start the run.
            if await self._operations.get_async(operation.operation_id) != launched:
                raise
            return
        if not won:
            raise ResumeInProgress(key)

    async def discard(self, session_id: str, key: str, actor_id: str, attempt_id: str) -> None:
        operation = await self._operations.get_async(f"resume:attempt:{attempt_id}")
        if operation and operation.tool_call_id in self._scoped_keys(session_id, key, actor_id):
            await self._operations.retire(operation.operation_id)
