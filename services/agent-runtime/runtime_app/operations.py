from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Protocol
from uuid import UUID

from sextans_common import Uuid7


class OperationIdentityConflict(RuntimeError):
    """A globally unique operation identity is already owned by another session."""


@dataclass(frozen=True)
class Operation:
    operation_id: str
    session_id: UUID
    tool_call_id: str
    tool_name: str
    correlation_id: str
    idempotency_key: str
    status: str
    output: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    run_id: str = ""
    actor_kind: str = "main_assistant"
    actor_id: str = "main"

    @property
    def terminal(self) -> bool:
        return self.status in {"completed", "failed", "cancelled"}


class OperationStore(Protocol):
    def get_by_tool_call(self, tool_call_id: str) -> Operation | None: ...

    def get(self, operation_id: str) -> Operation | None: ...

    def save(self, operation: Operation) -> bool: ...

    async def start(self, operation: Operation) -> Operation: ...

    async def complete(self, operation: Operation, event_id: str = "") -> bool: ...


class OperationResult:
    @staticmethod
    def accepted(context: Any, tool_name: str, operation_id: str | None = None) -> dict[str, Any]:
        return {
            "ok": True,
            "pending": True,
            "operation_id": operation_id or str(Uuid7.new()),
            "correlation_id": context.tool_call_id,
            "idempotency_key": context.tool_call_id,
            "tool_name": tool_name,
        }


class InMemoryOperationStore:
    def __init__(self) -> None:
        self._operations: dict[str, Operation] = {}
        self._delivered: set[str] = set()
        self.invocation_count = 0

    def get_by_tool_call(self, tool_call_id: str) -> Operation | None:
        return next(
            (item for item in self._operations.values() if item.tool_call_id == tool_call_id), None
        )

    def get_session_tool_call(self, session_id: UUID, tool_call_id: str) -> Operation | None:
        operation = self.get_by_tool_call(tool_call_id)
        return operation if operation is not None and operation.session_id == session_id else None

    def get(self, operation_id: str) -> Operation | None:
        return self._operations.get(operation_id)

    def save(self, operation: Operation) -> bool:
        current = self._operations.get(operation.operation_id)
        if current is not None and current.terminal:
            return False
        self._operations[operation.operation_id] = operation
        return True

    async def start(self, operation: Operation) -> Operation:
        existing = self.get(operation.operation_id)
        if existing is not None:
            return existing
        existing = self.get_session_tool_call(operation.session_id, operation.tool_call_id)
        if existing is not None:
            if not existing.terminal and operation.terminal:
                await self.complete(
                    replace(
                        existing,
                        status=operation.status,
                        output=operation.output,
                        error=operation.error,
                    )
                )
                return self.get_by_tool_call(operation.tool_call_id) or existing
            return existing
        self._operations[operation.operation_id] = operation
        return operation

    async def complete(self, operation: Operation, event_id: str = "") -> bool:
        return self.save(operation)

    async def terminal_operations(self) -> list[Operation]:
        return [item for item in self._operations.values() if item.terminal]

    async def claim_delivery(self, operation_id: str, receipt_id: str) -> bool:
        if operation_id in self._delivered:
            return False
        self._delivered.add(operation_id)
        return True

    async def mark_delivery(self, receipt_id: str, event_id: str) -> None:
        return None

    async def release_delivery(self, receipt_id: str) -> None:
        for operation_id in list(self._delivered):
            self._delivered.remove(operation_id)


class NullOperationStore(InMemoryOperationStore):
    pass


class OperationStoreGateway:
    """Async durability facade; the graph never performs database I/O itself."""

    def __init__(self, store) -> None:
        self._store = store

    async def get_by_tool_call_async(
        self, tool_call_id: str, session_id: UUID | None = None
    ) -> Operation | None:
        method = getattr(self._store, "get_by_tool_call_async", None)
        if method is not None:
            return await method(tool_call_id, session_id)
        scoped = getattr(self._store, "get_session_tool_call", None)
        if scoped is not None and session_id is not None:
            return scoped(session_id, tool_call_id)
        operation = self._store.get_by_tool_call(tool_call_id)
        if operation is not None and session_id is not None and operation.session_id != session_id:
            return None
        return operation

    async def get_async(self, operation_id: str) -> Operation | None:
        method = getattr(self._store, "get_async", None)
        if method is not None:
            return await method(operation_id)
        return self._store.get(operation_id)

    def get(self, operation_id: str) -> Operation | None:
        return self._store.get(operation_id)

    async def start(self, operation: Operation) -> Operation:
        return await self._store.start(operation)

    async def complete(self, operation: Operation, event_id: str = "") -> bool:
        return await self._store.complete(operation, event_id)

    async def terminal_operations(self) -> list[Operation]:
        return await self._store.terminal_operations()

    async def claim_delivery(self, operation_id: str, receipt_id: str) -> bool:
        return await self._store.claim_delivery(operation_id, receipt_id)

    async def mark_delivery(self, receipt_id: str, event_id: str) -> None:
        await self._store.mark_delivery(receipt_id, event_id)

    async def release_delivery(self, receipt_id: str) -> None:
        await self._store.release_delivery(receipt_id)
