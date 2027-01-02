from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from psycopg_pool import AsyncConnectionPool
from sextans.common.search import CjkBigramTokenizer

from runtime.app.memory.archive_store import PostgresMemoryArchiveRepository
from runtime.app.memory.authorization import MemoryAccess, MemoryAccessPolicy
from runtime.app.memory.card_store import PostgresMemoryCardRepository
from runtime.app.memory.clock import Clock, SystemClock
from runtime.app.memory.errors import MemoryError
from runtime.app.memory.l0 import (
    DEFAULT_L0_TOKEN_BUDGET,
    MemoryL0Layout,
    MemoryL0Reader,
    MemoryL0Source,
)
from runtime.app.memory.panel import MemoryCardPanel
from runtime.app.memory.service import (
    MemoryLedgerService,
    MemoryQueryService,
    MemoryRetrievalService,
)
from runtime.app.memory.sql_query import PostgresMemorySqlQuery
from runtime.app.memory.task_access import PostgresTaskAccessReader
from runtime.app.tools import ToolContext


class RuntimeMemory:
    """Facade wiring runtime-owned memory operations for the five built-in tools."""

    def __init__(
        self,
        retrieval: MemoryRetrievalService,
        ledger: MemoryLedgerService,
        query: MemoryQueryService,
        l0_source: MemoryL0Source,
        panel: MemoryCardPanel,
    ) -> None:
        self._retrieval = retrieval
        self._ledger = ledger
        self._query = query
        self._l0_source = l0_source
        self._panel = panel

    @property
    def l0_source(self) -> MemoryL0Source:
        return self._l0_source

    @property
    def panel(self) -> MemoryCardPanel:
        return self._panel

    @classmethod
    def from_pools(
        cls,
        *,
        pool: AsyncConnectionPool,
        archive_pool: AsyncConnectionPool,
        l0_max_tokens: int = DEFAULT_L0_TOKEN_BUDGET,
        clock: Clock | None = None,
        tokenizer: CjkBigramTokenizer | None = None,
    ) -> RuntimeMemory:
        tokenizer = tokenizer if tokenizer is not None else CjkBigramTokenizer()
        policy = MemoryAccessPolicy()
        task_access = PostgresTaskAccessReader(pool)
        access = MemoryAccess(task_access, policy)
        cards = PostgresMemoryCardRepository(pool, tokenizer)
        archive = PostgresMemoryArchiveRepository(archive_pool, tokenizer)
        l0 = MemoryL0Layout(max_tokens=l0_max_tokens)
        retrieval = MemoryRetrievalService(archive, cards, access, policy, tokenizer)
        ledger = MemoryLedgerService(
            cards,
            access,
            policy,
            l0,
            clock if clock is not None else SystemClock(),
            tokenizer,
        )
        query = MemoryQueryService(PostgresMemorySqlQuery(pool), access)
        return cls(
            retrieval,
            ledger,
            query,
            MemoryL0Reader(cards, l0),
            MemoryCardPanel(cards, task_access),
        )

    async def search(self, context: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        return await self._guard(self._retrieval.search, context, args)

    async def read(self, context: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        return await self._guard(self._retrieval.read, context, args)

    async def query(self, context: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        return await self._guard(self._query.query, context, args)

    async def write(self, context: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        return await self._guard(self._ledger.write, context, args)

    async def forget(self, context: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        return await self._guard(self._ledger.forget, context, args)

    @staticmethod
    async def _guard(
        operation: Callable[
            [ToolContext, dict[str, Any]], Awaitable[dict[str, Any]]
        ],
        context: ToolContext,
        args: dict[str, Any],
    ) -> dict[str, Any]:
        try:
            return await operation(context, args)
        except MemoryError as exc:
            return exc.payload()
