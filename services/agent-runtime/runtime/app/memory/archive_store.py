from __future__ import annotations

from uuid import UUID

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from sextans.common.search import CjkBigramTokenizer

from runtime.app.memory.records import (
    ActorRecordFilter,
    ArchiveRecord,
    RankedArchiveRecord,
)

_COLUMNS = (
    "e.record_id, e.tenant_id, e.user_id, e.session_id, e.sequence, e.kind, "
    "e.actor_kind, e.actor_id, e.role, e.content_text, e.sha256"
)
_COMPLETE_EXISTS = (
    "EXISTS (SELECT 1 FROM session.raw_archive_record r "
    "WHERE r.id = e.record_id AND r.complete = TRUE AND r.completed_at IS NOT NULL)"
)
_BASE_WHERE = (
    "e.tenant_id = %(tenant_id)s AND e.session_id = %(session_id)s "
    "AND e.user_id = %(owner_id)s AND e.kind <> 'model.request' "
    f"AND {_COMPLETE_EXISTS}"
)


class PostgresMemoryArchiveRepository:
    """Reads canonical raw run records directly from session raw archive tables."""

    def __init__(
        self, pool: AsyncConnectionPool, tokenizer: CjkBigramTokenizer | None = None
    ) -> None:
        self._pool = pool
        self._tokenizer = tokenizer if tokenizer is not None else CjkBigramTokenizer()

    async def search(
        self,
        scope: ActorRecordFilter,
        *,
        tenant_id: UUID,
        session_id: UUID,
        owner_id: UUID,
        query: str,
        row_limit: int,
    ) -> list[RankedArchiveRecord]:
        tsquery = self._tokenizer.tsquery(query)
        if tsquery is None:
            return []
        where, params = self._scope(scope, tenant_id, session_id, owner_id)
        params["tsquery"] = tsquery
        params["fetch_limit"] = self._fetch_limit(row_limit)
        sql = (
            f"SELECT {_COLUMNS}, "
            "ts_rank_cd(e.tsv_bigram, to_tsquery('simple', %(tsquery)s), 32) AS rank "
            "FROM session.raw_archive_search_entry e "
            "WHERE "
            f"{where} AND e.tsv_bigram @@ to_tsquery('simple', %(tsquery)s) "
            "ORDER BY ts_rank_cd(e.tsv_bigram, to_tsquery('simple', %(tsquery)s), 32) "
            "DESC, e.sequence ASC LIMIT %(fetch_limit)s"
        )
        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cursor:
            await cursor.execute(sql, params)
            rows = await cursor.fetchall()
        return [
            RankedArchiveRecord(rank=float(row["rank"]), record=self._record(row))
            for row in rows
        ]

    async def read(
        self, *, tenant_id: UUID, record_id: UUID
    ) -> ArchiveRecord | None:
        sql = (
            f"SELECT {_COLUMNS} FROM session.raw_archive_search_entry e "
            "WHERE e.record_id = %(record_id)s AND e.tenant_id = %(tenant_id)s "
            f"AND e.kind <> 'model.request' AND {_COMPLETE_EXISTS}"
        )
        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cursor:
            await cursor.execute(sql, {"tenant_id": tenant_id, "record_id": record_id})
            row = await cursor.fetchone()
        return self._record(row) if row is not None else None

    async def window(
        self,
        scope: ActorRecordFilter,
        *,
        tenant_id: UUID,
        session_id: UUID,
        owner_id: UUID,
        start_sequence: int,
        end_sequence: int | None,
        row_limit: int,
    ) -> list[ArchiveRecord]:
        where, params = self._scope(scope, tenant_id, session_id, owner_id)
        params["start_sequence"] = start_sequence
        params["fetch_limit"] = self._fetch_limit(row_limit)
        end_clause = ""
        if end_sequence is not None:
            end_clause = " AND e.sequence <= %(end_sequence)s"
            params["end_sequence"] = end_sequence
        sql = (
            f"SELECT {_COLUMNS} FROM session.raw_archive_search_entry e "
            f"WHERE {where} AND e.sequence >= %(start_sequence)s{end_clause} "
            "ORDER BY e.sequence ASC LIMIT %(fetch_limit)s"
        )
        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cursor:
            await cursor.execute(sql, params)
            rows = await cursor.fetchall()
        return [self._record(row) for row in rows]

    @staticmethod
    def _scope(
        scope: ActorRecordFilter,
        tenant_id: UUID,
        session_id: UUID,
        owner_id: UUID,
    ) -> tuple[str, dict]:
        params: dict = {
            "tenant_id": tenant_id,
            "session_id": session_id,
            "owner_id": owner_id,
        }
        if scope.runtime_actors_only:
            actor_sql = (
                "e.actor_kind IN ('main_assistant', 'teammate') AND e.actor_id <> ''"
            )
        else:
            actor_sql = "e.actor_kind = %(actor_kind)s AND e.actor_id = %(actor_id)s"
            params["actor_kind"] = scope.actor_kind
            params["actor_id"] = scope.actor_id
        return f"{_BASE_WHERE} AND {actor_sql}", params

    @staticmethod
    def _fetch_limit(row_limit: int) -> int:
        return min(max(1, row_limit), 100) + 1

    @staticmethod
    def _record(row: dict) -> ArchiveRecord:
        return ArchiveRecord(
            record_id=row["record_id"],
            tenant_id=row["tenant_id"],
            user_id=row["user_id"],
            session_id=row["session_id"],
            sequence=row["sequence"],
            kind=row["kind"],
            actor_kind=row["actor_kind"],
            actor_id=row["actor_id"],
            role=row["role"],
            content=row["content_text"],
            sha256=row["sha256"],
        )
