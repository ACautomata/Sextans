from __future__ import annotations

from typing import Protocol
from uuid import UUID

from sextans.common.search import CjkBigramTokenizer

from memory.application.archive.model import (
    ActorRecordFilter,
    ArchiveRecordCandidate,
)
from memory.config import ArchiveSearchMode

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


class ArchiveSearchStrategy(Protocol):
    def statement(
        self, where: str, params: dict, query: str, fetch_limit: int
    ) -> tuple[str, dict] | None: ...


class BigramArchiveSearch:
    """Application-built CJK bigram tsvector GIN lexical matching."""

    def __init__(self, tokenizer: CjkBigramTokenizer | None = None) -> None:
        self._tokenizer = tokenizer or CjkBigramTokenizer()

    def statement(
        self, where: str, params: dict, query: str, fetch_limit: int
    ) -> tuple[str, dict] | None:
        tsquery = self._tokenizer.tsquery(query)
        if tsquery is None:
            return None
        bound = {
            **params,
            "tsquery": tsquery,
            "fetch_limit": fetch_limit,
        }
        sql = (
            f"SELECT {_COLUMNS} FROM session.raw_archive_search_entry e "
            f"WHERE {where} AND e.tsv_bigram @@ to_tsquery('simple', %(tsquery)s) "
            "ORDER BY ts_rank_cd(e.tsv_bigram, to_tsquery('simple', %(tsquery)s), 32) "
            "DESC, e.sequence ASC LIMIT %(fetch_limit)s"
        )
        return sql, bound


class TrigramArchiveSearch:
    """pg_trgm-backed ILIKE lexical matching scored by matched term count."""

    def __init__(
        self,
        tokenizer: CjkBigramTokenizer | None = None,
        max_terms: int = 16,
    ) -> None:
        if max_terms < 1:
            raise ValueError("max_terms must be at least 1")
        self._tokenizer = tokenizer or CjkBigramTokenizer()
        self._max_terms = max_terms

    def statement(
        self, where: str, params: dict, query: str, fetch_limit: int
    ) -> tuple[str, dict] | None:
        tokens = self._tokenizer.query_tokens(query)[: self._max_terms]
        if not tokens:
            return None
        bound = {**params, "fetch_limit": fetch_limit}
        clauses: list[str] = []
        scores: list[str] = []
        for index, token in enumerate(tokens):
            key = f"trgm_term_{index}"
            bound[key] = f"%{self._escape_like(token)}%"
            condition = f"e.content_text ILIKE %({key})s"
            clauses.append(condition)
            scores.append(f"({condition})::int")
        sql = (
            f"SELECT {_COLUMNS} FROM session.raw_archive_search_entry e "
            f"WHERE {where} AND ({' OR '.join(clauses)}) "
            f"ORDER BY ({' + '.join(scores)}) DESC, e.sequence ASC "
            "LIMIT %(fetch_limit)s"
        )
        return sql, bound

    @staticmethod
    def _escape_like(term: str) -> str:
        return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class PostgresArchiveSearchRepository:
    """Postgres lexical search plus btree sequence/id reads on derived entries."""

    def __init__(
        self, hot_notes, mode: ArchiveSearchMode = "bigram"
    ) -> None:
        if mode not in ("bigram", "pg_trgm"):
            raise ValueError(f"unsupported archive search mode: {mode!r}")
        self._pool = hot_notes.pool
        self._strategy: ArchiveSearchStrategy = (
            BigramArchiveSearch() if mode == "bigram" else TrigramArchiveSearch()
        )

    async def search(
        self,
        scope: ActorRecordFilter,
        *,
        tenant_id: UUID,
        session_id: UUID,
        owner_id: UUID,
        query: str,
        row_limit: int,
    ) -> list[ArchiveRecordCandidate]:
        where, params = self._scope(scope, tenant_id, session_id, owner_id)
        built = self._strategy.statement(
            where, params, query, self._fetch_limit(row_limit)
        )
        if built is None:
            return []
        cursor_query, bound = built
        async with self._pool.connection() as conn:
            cursor = await conn.execute(cursor_query, bound)
            rows = await cursor.fetchall()
        return [self._candidate(row) for row in rows]

    async def read(
        self, *, tenant_id: UUID, record_id: UUID
    ) -> ArchiveRecordCandidate | None:
        query = (
            f"SELECT {_COLUMNS} FROM session.raw_archive_search_entry e "
            "WHERE e.record_id = %(record_id)s AND e.tenant_id = %(tenant_id)s "
            f"AND e.kind <> 'model.request' AND {_COMPLETE_EXISTS}"
        )
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                query, {"tenant_id": tenant_id, "record_id": record_id}
            )
            row = await cursor.fetchone()
        return self._candidate(row) if row is not None else None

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
    ) -> list[ArchiveRecordCandidate]:
        where, params = self._scope(
            scope, tenant_id, session_id, owner_id
        )
        params["start_sequence"] = start_sequence
        params["fetch_limit"] = self._fetch_limit(row_limit)
        end_clause = ""
        if end_sequence is not None:
            end_clause = " AND e.sequence <= %(end_sequence)s"
            params["end_sequence"] = end_sequence
        query = (
            f"SELECT {_COLUMNS} FROM session.raw_archive_search_entry e "
            f"WHERE {where} AND e.sequence >= %(start_sequence)s{end_clause} "
            "ORDER BY e.sequence ASC LIMIT %(fetch_limit)s"
        )
        async with self._pool.connection() as conn:
            cursor = await conn.execute(query, params)
            rows = await cursor.fetchall()
        return [self._candidate(row) for row in rows]

    @staticmethod
    def _scope(
        scope: ActorRecordFilter,
        tenant_id: UUID,
        session_id: UUID,
        owner_id: UUID,
    ) -> tuple[str, dict]:
        params = {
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
    def _candidate(row: dict) -> ArchiveRecordCandidate:
        return ArchiveRecordCandidate(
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
