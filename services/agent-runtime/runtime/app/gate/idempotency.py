from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from typing import Protocol

from runtime.app.gate.model import InterruptNotPending


class ResumeInProgress(RuntimeError):
    """A winning receipt is still being archived or registered for launch."""


@dataclass(frozen=True)
class ResumeReservation:
    run_id: str
    acquired: bool
    attempt_id: str = ""


@dataclass(frozen=True)
class ResumeReceipt:
    run_id: str
    interrupt_id: str
    actor_id: str = "main"
    fingerprint: str | None = None
    attempt_id: str | None = None
    reserved_at: float | None = None

    def replay(self, interrupt_id: str, fingerprint: str) -> ResumeReservation:
        if self.interrupt_id != interrupt_id or self.fingerprint != fingerprint:
            raise InterruptNotPending(interrupt_id)
        if self.reserved_at is not None:
            raise ResumeInProgress(interrupt_id)
        return ResumeReservation(self.run_id, acquired=False)


class IdempotencyStore(Protocol):
    async def get(
        self, session_id: str, key: str, actor_id: str = "main"
    ) -> ResumeReceipt | None: ...

    async def get_by_interrupt(
        self, session_id: str, interrupt_id: str, actor_id: str = "main"
    ) -> ResumeReceipt | None: ...

    async def put_if_absent(
        self, session_id: str, key: str, receipt: ResumeReceipt
    ) -> ResumeReceipt: ...

    async def launch(self, session_id: str, key: str, actor_id: str, attempt_id: str) -> None: ...

    async def discard(self, session_id: str, key: str, actor_id: str, attempt_id: str) -> None: ...


class InMemoryIdempotencyStore:
    """Process-local idempotency receipts for interrupt resumes."""

    def __init__(self) -> None:
        self._receipts: dict[tuple[str, str, str], ResumeReceipt] = {}
        self._lock = asyncio.Lock()

    async def get(self, session_id: str, key: str, actor_id: str = "main") -> ResumeReceipt | None:
        async with self._lock:
            return self._receipts.get((session_id, actor_id, key))

    async def get_by_interrupt(
        self, session_id: str, interrupt_id: str, actor_id: str = "main"
    ) -> ResumeReceipt | None:
        async with self._lock:
            return self._find_interrupt_receipt(session_id, interrupt_id, actor_id)

    def _find_interrupt_receipt(
        self, session_id: str, interrupt_id: str, actor_id: str
    ) -> ResumeReceipt | None:
        for (receipt_session, _actor, _key), receipt in self._receipts.items():
            if (
                receipt_session == session_id
                and receipt.interrupt_id == interrupt_id
                and receipt.actor_id == actor_id
            ):
                return receipt
        return None

    async def put_if_absent(
        self, session_id: str, key: str, receipt: ResumeReceipt
    ) -> ResumeReceipt:
        async with self._lock:
            existing = self._receipts.get((session_id, receipt.actor_id, key))
            if existing is not None:
                return existing
            existing = self._find_interrupt_receipt(
                session_id, receipt.interrupt_id, receipt.actor_id
            )
            if existing is not None:
                return existing
            self._receipts[(session_id, receipt.actor_id, key)] = receipt
            return receipt

    async def launch(self, session_id: str, key: str, actor_id: str, attempt_id: str) -> None:
        async with self._lock:
            identity = (session_id, actor_id, key)
            receipt = self._receipts.get(identity)
            if not receipt or receipt.attempt_id != attempt_id or receipt.reserved_at is None:
                raise ResumeInProgress(key)
            self._receipts[identity] = replace(receipt, reserved_at=None)

    async def discard(self, session_id: str, key: str, actor_id: str, attempt_id: str) -> None:
        async with self._lock:
            identity = (session_id, actor_id, key)
            receipt = self._receipts.get(identity)
            if receipt and receipt.attempt_id == attempt_id and receipt.reserved_at is not None:
                self._receipts.pop(identity)
