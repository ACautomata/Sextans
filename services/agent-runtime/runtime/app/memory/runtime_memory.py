from __future__ import annotations

from typing import Any

from psycopg_pool import AsyncConnectionPool
from sextans.common.search import CjkBigramTokenizer

from runtime.app.memory.archive_store import PostgresMemoryArchiveRepository
from runtime.app.memory.authorization import MemoryAccess, MemoryAccessPolicy
from runtime.app.memory.card_store import PostgresMemoryCardRepository
from runtime.app.memory.clock import Clock, SystemClock
from runtime.app.memory.errors import MemoryError
from runtime.app.memory.l0 import DEFAULT_L0_TOKEN_BUDGET, MemoryL0Layout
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
    ) -> None:
        self._retrieval = retrieval
        self._ledger = ledger
        self._query = query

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
        access = MemoryAccess(PostgresTaskAccessReader(pool), policy)
        cards = PostgresMemoryCardRepository(pool, tokenizer)
        archive = PostgresMemoryArchiveRepository(archive_pool, tokenizer)
        l0 = MemoryL0Layout(max_tokens=l0_max_tokens)
        retrieval = MemoryRetrievalService(archive, cards, access, tokenizer)
        ledger = MemoryLedgerService(
            cards, access, l0, clock if clock is not None else SystemClock(), tokenizer
        )
        query = MemoryQueryService(PostgresMemorySqlQuery(pool), access)
        return cls(retrieval, ledger, query)

    async def search(self, context: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        try:
            return await self._retrieval.search(context, args)
        except MemoryError as exc:
            return exc.payload()

    async def read(self, context: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        try:
            return await self._retrieval.read(context, args)
        except MemoryError as exc:
            return exc.payload()

    async def query(self, context: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        try:
            return await self._query.query(context, args)
        except MemoryError as exc:
            return exc.payload()

    async def write(self, context: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        try:
            return await self._ledger.write(context, args)
        except MemoryError as exc:
            return exc.payload()

    async def forget(self, context: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
        try:
            return await self._ledger.forget(context, args)
        except MemoryError as exc:
            return exc.payload()
