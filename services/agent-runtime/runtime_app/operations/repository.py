from __future__ import annotations

from typing import Protocol

from runtime_app.operations.model import Operation


class OperationStore(Protocol):
    def get_by_tool_call(
        self,
        tool_call_id: str,
        *,
        session_id: str | None = None,
        actor_id: str | None = None,
        work_id: str | None = None,
    ) -> Operation | None: ...

    async def get_by_tool_call_async(
        self,
        tool_call_id: str,
        *,
        session_id: str | None = None,
        actor_id: str | None = None,
        work_id: str | None = None,
    ) -> Operation | None: ...

    def get(self, operation_id: str) -> Operation | None: ...

    async def get_async(self, operation_id: str) -> Operation | None: ...

    def save(self, operation: Operation) -> bool: ...

    async def start(self, operation: Operation) -> Operation: ...

    async def complete(self, operation: Operation, event_id: str = "") -> bool: ...

    async def adopt_pending(self, operation: Operation, *, previous_id: str) -> Operation: ...

    async def retire(self, operation_id: str) -> None: ...

    async def find_resume(
        self, session_id: str, interrupt_id: str, actor_id: str
    ) -> Operation | None: ...

    async def terminal_operations(self) -> list[Operation]: ...

    async def claim_delivery(self, operation_id: str, receipt_id: str) -> bool: ...

    async def mark_delivery(self, receipt_id: str, event_id: str) -> None: ...

    async def release_delivery(self, receipt_id: str) -> None: ...


class OperationStoreGateway:
    """Explicit async facade over an OperationStore port; the graph performs no database I/O."""

    def __init__(self, store: OperationStore) -> None:
        self._store = store

    async def get_by_tool_call_async(
        self,
        tool_call_id: str,
        *,
        session_id: str | None = None,
        actor_id: str | None = None,
        work_id: str | None = None,
    ) -> Operation | None:
        return await self._store.get_by_tool_call_async(
            tool_call_id, session_id=session_id, actor_id=actor_id, work_id=work_id
        )

    async def get_async(self, operation_id: str) -> Operation | None:
        return await self._store.get_async(operation_id)

    def get(self, operation_id: str) -> Operation | None:
        return self._store.get(operation_id)

    async def start(self, operation: Operation) -> Operation:
        return await self._store.start(operation)

    async def complete(self, operation: Operation, event_id: str = "") -> bool:
        return await self._store.complete(operation, event_id)

    async def adopt_pending(self, operation: Operation, *, previous_id: str) -> Operation:
        return await self._store.adopt_pending(operation, previous_id=previous_id)

    async def retire(self, operation_id: str) -> None:
        await self._store.retire(operation_id)

    async def find_resume(
        self, session_id: str, interrupt_id: str, actor_id: str
    ) -> Operation | None:
        return await self._store.find_resume(session_id, interrupt_id, actor_id)

    async def terminal_operations(self) -> list[Operation]:
        return await self._store.terminal_operations()

    async def claim_delivery(self, operation_id: str, receipt_id: str) -> bool:
        return await self._store.claim_delivery(operation_id, receipt_id)

    async def mark_delivery(self, receipt_id: str, event_id: str) -> None:
        await self._store.mark_delivery(receipt_id, event_id)

    async def release_delivery(self, receipt_id: str) -> None:
        await self._store.release_delivery(receipt_id)
