from __future__ import annotations

from dataclasses import replace

from runtime.app.operations.model import Operation, OperationIdentityConflict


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

    async def get_by_tool_call_async(
        self,
        tool_call_id: str,
        *,
        session_id: str | None = None,
        actor_id: str | None = None,
        work_id: str | None = None,
    ) -> Operation | None:
        return self.get_by_tool_call(
            tool_call_id, session_id=session_id, actor_id=actor_id, work_id=work_id
        )

    def get(self, operation_id: str) -> Operation | None:
        return self._operations.get(operation_id)

    async def get_async(self, operation_id: str) -> Operation | None:
        return self.get(operation_id)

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
        operation = self.get(operation_id)
        if operation and operation.tool_name == "human_confirmation" and operation.terminal:
            return
        self._operations.pop(operation_id, None)

    async def find_resume(
        self, session_id: str, interrupt_id: str, actor_id: str
    ) -> Operation | None:
        for operation in self._operations.values():
            if (
                operation.tool_name == "human_confirmation"
                and str(operation.session_id) == session_id
                and operation.correlation_id == interrupt_id
                and (operation.output or {}).get("actor_id", "main") == actor_id
            ):
                return operation
        return None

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
