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
    work_id: str = ""

    @property
    def terminal(self) -> bool:
        return self.status in {"completed", "failed", "cancelled", "indeterminate"}


class OperationStore(Protocol):
    def get_by_tool_call(
        self,
        tool_call_id: str,
        *,
        session_id: str | None = None,
        actor_id: str | None = None,
        work_id: str | None = None,
    ) -> Operation | None: ...

    def get(self, operation_id: str) -> Operation | None: ...

    def save(self, operation: Operation) -> bool: ...

    async def start(self, operation: Operation) -> Operation: ...

    async def complete(self, operation: Operation, event_id: str = "") -> bool: ...

    async def retire(self, operation_id: str) -> None: ...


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

    def get_by_tool_call(
        self,
        tool_call_id: str,
        *,
        session_id: str | None = None,
        actor_id: str | None = None,
        work_id: str | None = None,
    ) -> Operation | None:
        return next(
            (
                item
                for item in self._operations.values()
                if item.tool_call_id == tool_call_id
                and (session_id is None or str(item.session_id) == session_id)
                and (actor_id is None or item.actor_id == actor_id)
                and (work_id is None or item.work_id == work_id)
            ),
            None,
        )

    def get(self, operation_id: str) -> Operation | None:
        return self._operations.get(operation_id)

    def save(self, operation: Operation) -> bool:
        current = self._operations.get(operation.operation_id)
        if current is not None and current.terminal and current.status != "indeterminate":
            return False
        self._operations[operation.operation_id] = operation
        return True

    async def start(self, operation: Operation) -> Operation:
        existing = self.get(operation.operation_id)
        if existing is not None:
            return existing
        existing = self.get_by_tool_call(
            operation.tool_call_id,
            session_id=str(operation.session_id),
            actor_id=operation.actor_id,
            work_id=operation.work_id,
        )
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
                return (
                    self.get_by_tool_call(
                        operation.tool_call_id,
                        session_id=str(operation.session_id),
                        actor_id=operation.actor_id,
                        work_id=operation.work_id,
                    )
                    or existing
                )
            return existing
        self._operations[operation.operation_id] = operation
        return operation

    async def complete(self, operation: Operation, event_id: str = "") -> bool:
        return self.save(operation)

    async def adopt_pending(self, operation: Operation, *, previous_id: str) -> Operation:
        existing = self._operations.get(operation.operation_id)
        if existing is not None:
            return existing
        previous = self._operations.get(previous_id)
        if previous is None or previous.status not in {"pending", "indeterminate"}:
            return await self.start(operation)
        for field in ("session_id", "tool_call_id", "actor_id", "work_id"):
            if getattr(previous, field) != getattr(operation, field):
                raise OperationIdentityConflict("accepted operation identity differs")
        self._operations.pop(previous_id)
        self._operations[operation.operation_id] = operation
        if previous_id in self._delivered:
            self._delivered.remove(previous_id)
            self._delivered.add(operation.operation_id)
        return operation

    async def retire(self, operation_id: str) -> None:
        self._operations.pop(operation_id, None)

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
        self,
        tool_call_id: str,
        *,
        session_id: str | None = None,
        actor_id: str | None = None,
        work_id: str | None = None,
    ) -> Operation | None:
        method = getattr(self._store, "get_by_tool_call_async", None)
        if method is not None:
            return await method(
                tool_call_id, session_id=session_id, actor_id=actor_id, work_id=work_id
            )
        return self._store.get_by_tool_call(
            tool_call_id, session_id=session_id, actor_id=actor_id, work_id=work_id
        )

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

    async def adopt_pending(self, operation: Operation, *, previous_id: str) -> Operation:
        method = getattr(self._store, "adopt_pending", None)
        if method is None:
            return await self.start(operation)
        return await method(operation, previous_id=previous_id)

    async def retire(self, operation_id: str) -> None:
        await self._store.retire(operation_id)

    async def find_resume(
        self, session_id: str, interrupt_id: str, actor_id: str
    ) -> Operation | None:
        method = getattr(self._store, "find_resume", None)
        if method is not None:
            return await method(session_id, interrupt_id, actor_id)
        for operation in await self.terminal_operations():
            if (
                operation.tool_name == "human_confirmation"
                and str(operation.session_id) == session_id
                and operation.correlation_id == interrupt_id
                and (operation.output or {}).get("actor_id", "main") == actor_id
            ):
                return operation
        return None

    async def terminal_operations(self) -> list[Operation]:
        return await self._store.terminal_operations()

    async def claim_delivery(self, operation_id: str, receipt_id: str) -> bool:
        return await self._store.claim_delivery(operation_id, receipt_id)

    async def mark_delivery(self, receipt_id: str, event_id: str) -> None:
        await self._store.mark_delivery(receipt_id, event_id)

    async def release_delivery(self, receipt_id: str) -> None:
        await self._store.release_delivery(receipt_id)
