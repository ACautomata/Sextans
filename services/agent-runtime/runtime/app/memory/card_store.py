from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool
from sextans.common.search import CjkBigramTokenizer

from runtime.app.memory.card import MemoryCard, MemoryCardEvent, MemoryCardKind, MemoryCardState
from runtime.app.memory.errors import MemoryConflict
from runtime.app.memory.records import (
    ActorRecordFilter,
    ArchiveRecordReference,
    RankedCard,
)

_COLUMNS = (
    "card_id, tenant_id, session_id, card_key, version, kind, value, refs, tags, "
    "pinned, state, superseded_by, valid_to, idempotency_key, author_user_id, "
    "actor_kind, actor_id, actor_role, content_sha256, created_at"
)
_INSERT_COLUMNS = (
    "card_id, tenant_id, session_id, card_key, version, kind, value, value_tsv, "
    "refs, tags, pinned, state, superseded_by, valid_to, idempotency_key, "
    "author_user_id, actor_kind, actor_id, actor_role, content_sha256, created_at"
)
_INSERT_PLACEHOLDERS = ", ".join(["%s"] * 21)


class PostgresCardTransaction:
    """Session-serialized card mutations inside one Postgres transaction."""

    def __init__(
        self, conn: AsyncConnection, tenant_id: UUID, session_id: UUID
    ) -> None:
        self._conn = conn
        self._tenant_id = tenant_id
        self._session_id = session_id

    async def _fetchone(
        self, sql: str, params: tuple[Any, ...]
    ) -> dict[str, Any] | None:
        async with self._conn.cursor(row_factory=dict_row) as cursor:
            await cursor.execute(sql, params)
            return await cursor.fetchone()

    async def _fetchall(
        self, sql: str, params: tuple[Any, ...]
    ) -> list[dict[str, Any]]:
        async with self._conn.cursor(row_factory=dict_row) as cursor:
            await cursor.execute(sql, params)
            return list(await cursor.fetchall())

    async def find_by_idempotency_key(
        self, idempotency_key: str
    ) -> MemoryCard | None:
        row = await self._fetchone(
            f"SELECT {_COLUMNS} FROM runtime_memory.memory_card "
            "WHERE tenant_id = %s AND session_id = %s AND idempotency_key = %s "
            "ORDER BY version ASC LIMIT 1",
            (self._tenant_id, self._session_id, idempotency_key),
        )
        return PostgresMemoryCardRepository.card_from_row(row) if row else None

    async def find_by_id(self, card_id: UUID) -> MemoryCard | None:
        row = await self._fetchone(
            f"SELECT {_COLUMNS} FROM runtime_memory.memory_card "
            "WHERE tenant_id = %s AND session_id = %s AND card_id = %s",
            (self._tenant_id, self._session_id, card_id),
        )
        return PostgresMemoryCardRepository.card_from_row(row) if row else None

    async def latest_for_key(self, key: str) -> MemoryCard | None:
        row = await self._fetchone(
            f"SELECT {_COLUMNS} FROM runtime_memory.memory_card "
            "WHERE tenant_id = %s AND session_id = %s AND card_key = %s "
            "ORDER BY version DESC LIMIT 1",
            (self._tenant_id, self._session_id, key),
        )
        return PostgresMemoryCardRepository.card_from_row(row) if row else None

    async def active_cards(self) -> list[MemoryCard]:
        rows = await self._fetchall(
            f"SELECT {_COLUMNS} FROM runtime_memory.memory_card "
            "WHERE tenant_id = %s AND session_id = %s AND state = 'active' "
            "ORDER BY card_key ASC, version ASC",
            (self._tenant_id, self._session_id),
        )
        return [PostgresMemoryCardRepository.card_from_row(row) for row in rows]

    async def load_record_references(
        self, record_ids: Sequence[UUID]
    ) -> list[ArchiveRecordReference]:
        if not record_ids:
            return []
        rows = await self._fetchall(
            "SELECT id, tenant_id, session_id, user_id, kind, actor_kind, actor_id, "
            "complete, completed_at FROM session.raw_archive_record "
            "WHERE id = ANY(%s)",
            (list(record_ids),),
        )
        return [
            ArchiveRecordReference(
                record_id=row["id"],
                tenant_id=row["tenant_id"],
                session_id=row["session_id"],
                user_id=row["user_id"],
                kind=row["kind"],
                actor_kind=row["actor_kind"],
                actor_id=row["actor_id"],
                complete=row["complete"],
                completed_at=row["completed_at"],
            )
            for row in rows
        ]

    async def insert_card(self, card: MemoryCard, *, value_tsv: str) -> None:
        await self._conn.execute(
            f"INSERT INTO runtime_memory.memory_card ({_INSERT_COLUMNS}) "
            f"VALUES ({_INSERT_PLACEHOLDERS})",
            (
                card.card_id,
                card.tenant_id,
                card.session_id,
                card.key,
                card.version,
                card.kind.value,
                card.value,
                value_tsv,
                Jsonb(list(card.refs)),
                Jsonb(list(card.tags)),
                card.pinned,
                card.state.value,
                card.superseded_by,
                card.valid_to,
                card.idempotency_key,
                card.author_user_id,
                card.actor_kind,
                card.actor_id,
                card.actor_role,
                card.content_sha256,
                card.created_at,
            ),
        )

    async def supersede(
        self, card_id: UUID, *, superseded_by: UUID, valid_to: datetime
    ) -> None:
        async with self._conn.cursor(row_factory=dict_row) as cursor:
            await cursor.execute(
                "UPDATE runtime_memory.memory_card "
                "SET state = 'superseded', superseded_by = %s, valid_to = %s "
                "WHERE card_id = %s AND tenant_id = %s AND session_id = %s "
                "AND state = 'active' RETURNING card_id",
                (superseded_by, valid_to, card_id, self._tenant_id, self._session_id),
            )
            updated = await cursor.fetchone()
        if updated is None:
            raise MemoryConflict(
                "记忆卡片状态已变化，无法 supersede",
                details={"card_id": str(card_id)},
            )

    async def insert_event(self, event: MemoryCardEvent) -> None:
        await self._conn.execute(
            "INSERT INTO runtime_memory.memory_card_event "
            "(event_id, tenant_id, session_id, card_id, card_key, version, event_type, "
            "content_sha256, actor_kind, actor_id, author_user_id, data, created_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                event.event_id,
                self._tenant_id,
                self._session_id,
                event.revision_id,
                str(event.data.get("key", "")),
                event.version,
                event.type,
                event.content_sha256,
                event.actor_kind,
                event.memory_actor_id,
                event.actor_id,
                Jsonb(event.data),
                event.created_at,
            ),
        )


class PostgresMemoryCardRepository:
    """Postgres storage for versioned session memory cards in runtime_memory."""

    def __init__(
        self, pool: AsyncConnectionPool, tokenizer: CjkBigramTokenizer | None = None
    ) -> None:
        self._pool = pool
        self._tokenizer = tokenizer if tokenizer is not None else CjkBigramTokenizer()

    @staticmethod
    def card_from_row(row: dict[str, Any]) -> MemoryCard:
        return MemoryCard(
            card_id=row["card_id"],
            tenant_id=row["tenant_id"],
            session_id=row["session_id"],
            key=row["card_key"],
            version=row["version"],
            kind=MemoryCardKind(row["kind"]),
            value=row["value"],
            refs=tuple(row["refs"]),
            tags=tuple(row["tags"]),
            pinned=row["pinned"],
            state=MemoryCardState(row["state"]),
            superseded_by=row["superseded_by"],
            valid_to=row["valid_to"],
            idempotency_key=row["idempotency_key"],
            author_user_id=row["author_user_id"],
            actor_kind=row["actor_kind"],
            actor_id=row["actor_id"],
            actor_role=row["actor_role"],
            content_sha256=row["content_sha256"],
            created_at=row["created_at"],
        )

    @asynccontextmanager
    async def transaction(
        self, *, tenant_id: UUID, session_id: UUID
    ) -> AsyncIterator[PostgresCardTransaction]:
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"runtime_memory:{tenant_id}:{session_id}",),
            )
            yield PostgresCardTransaction(conn, tenant_id, session_id)

    async def pinned_cards(
        self, *, tenant_id: UUID, session_id: UUID
    ) -> list[MemoryCard]:
        sql = (
            f"SELECT {_COLUMNS} FROM runtime_memory.memory_card "
            "WHERE tenant_id = %s AND session_id = %s "
            "AND state = 'active' AND pinned = TRUE "
            "ORDER BY card_key ASC, version ASC"
        )
        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cursor:
            await cursor.execute(sql, (tenant_id, session_id))
            rows = await cursor.fetchall()
        return [self.card_from_row(row) for row in rows]

    async def active_cards(
        self, *, tenant_id: UUID, session_id: UUID
    ) -> list[MemoryCard]:
        sql = (
            f"SELECT {_COLUMNS} FROM runtime_memory.memory_card "
            "WHERE tenant_id = %s AND session_id = %s AND state = 'active' "
            "ORDER BY card_key ASC, version ASC"
        )
        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cursor:
            await cursor.execute(sql, (tenant_id, session_id))
            rows = await cursor.fetchall()
        return [self.card_from_row(row) for row in rows]

    async def search_cards(
        self,
        card_filter: ActorRecordFilter | None,
        *,
        tenant_id: UUID,
        session_id: UUID,
        query: str,
        row_limit: int,
    ) -> list[RankedCard]:
        tsquery = self._tokenizer.tsquery(query)
        if tsquery is None:
            return []
        params: dict[str, Any] = {
            "tenant_id": tenant_id,
            "session_id": session_id,
            "tsquery": tsquery,
            "fetch_limit": min(max(1, row_limit), 100) + 1,
        }
        actor_sql = ""
        if card_filter is not None and not card_filter.runtime_actors_only:
            actor_sql = " AND actor_kind = %(actor_kind)s AND actor_id = %(actor_id)s"
            params["actor_kind"] = card_filter.actor_kind
            params["actor_id"] = card_filter.actor_id
        sql = (
            f"SELECT {_COLUMNS}, "
            "ts_rank_cd(value_tsv, to_tsquery('simple', %(tsquery)s), 32) AS rank "
            "FROM runtime_memory.memory_card "
            "WHERE tenant_id = %(tenant_id)s AND session_id = %(session_id)s "
            "AND state = 'active' "
            f"{actor_sql} "
            "AND value_tsv @@ to_tsquery('simple', %(tsquery)s) "
            "ORDER BY ts_rank_cd(value_tsv, to_tsquery('simple', %(tsquery)s), 32) DESC, "
            "card_key ASC, version ASC LIMIT %(fetch_limit)s"
        )
        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cursor:
            await cursor.execute(sql, params)
            rows = await cursor.fetchall()
        return [
            RankedCard(rank=float(row["rank"]), card=self.card_from_row(row))
            for row in rows
        ]
