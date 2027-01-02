from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from sextans.contracts import CorpusVisibility, SourceType

from knowledge.application.knowledge.model import (
    Chunk,
    ChunkRecord,
    Corpus,
    Document,
    RetrievalLogEntry,
    RetrievedChunk,
    SearchCriteria,
)
from knowledge.application.knowledge.tokenizer import SearchTokenizer

CHUNK_COLUMNS = (
    "ch.id, ch.tenant_id, ch.document_id, ch.corpus_id, ch.chunk_index, ch.content, "
    "ch.locator, ch.token_count, ch.embedding_model, ch.metadata, ch.created_at"
)

JOIN_COLUMNS = (
    "d.title AS d_title, d.authors AS d_authors, d.year AS d_year, "
    "d.identifier AS d_identifier, d.source_url AS d_source_url, d.object_key AS d_object_key, "
    "d.file_hash AS d_file_hash, d.status AS d_status, d.version AS d_version, "
    "d.metadata AS d_metadata, d.created_at AS d_created_at, d.updated_at AS d_updated_at, "
    "co.name AS c_name, co.source_type AS c_source_type, co.visibility AS c_visibility, "
    "co.allowed_roles AS c_allowed_roles, co.document_count AS c_document_count, "
    "co.created_at AS c_created_at, co.updated_at AS c_updated_at"
)

FROM_JOIN = """
FROM chunk ch
JOIN document d ON d.id = ch.document_id AND d.tenant_id = ch.tenant_id
JOIN corpus co ON co.id = ch.corpus_id AND co.tenant_id = ch.tenant_id
"""

DOCUMENT_COLUMNS = (
    "id, tenant_id, corpus_id, title, authors, year, identifier, source_url, object_key, "
    "file_hash, status, version, metadata, created_at, updated_at"
)

CORPUS_COLUMNS = (
    "id, tenant_id, name, source_type, visibility, allowed_roles, document_count, "
    "created_at, updated_at"
)


class PostgresKnowledgeRepository:
    """PostgreSQL adapter owning the knowledge database; enforces tenant + ACL in SQL."""

    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool

    @classmethod
    async def connect(cls, conninfo: str) -> PostgresKnowledgeRepository:
        pool = AsyncConnectionPool(
            conninfo=conninfo,
            open=False,
            kwargs={"row_factory": dict_row},
        )
        await pool.open()
        return cls(pool)

    async def close(self) -> None:
        await self._pool.close()

    async def ping(self) -> bool:
        async with self._pool.connection() as conn:
            await conn.execute("SELECT 1")
        return True

    async def list_corpora(self, tenant_id: UUID, role: str | None) -> list[Corpus]:
        sql = f"""
        SELECT {CORPUS_COLUMNS}
        FROM corpus
        WHERE tenant_id = %s
          AND (visibility = 'tenant' OR (visibility = 'restricted' AND %s = ANY(allowed_roles)))
        ORDER BY name, id
        """
        async with self._pool.connection() as conn:
            cursor = await conn.execute(sql, (tenant_id, role or ""))
            rows = await cursor.fetchall()
        return [Corpus.from_row(row) for row in rows]

    async def list_all_corpora(self, tenant_id: UUID) -> list[Corpus]:
        sql = f"""
        SELECT {CORPUS_COLUMNS}
        FROM corpus
        WHERE tenant_id = %s
        ORDER BY name, id
        """
        async with self._pool.connection() as conn:
            cursor = await conn.execute(sql, (tenant_id,))
            rows = await cursor.fetchall()
        return [Corpus.from_row(row) for row in rows]

    async def list_documents(self, tenant_id: UUID, corpus_id: UUID) -> list[Document]:
        sql = f"""
        SELECT {DOCUMENT_COLUMNS} FROM document
        WHERE tenant_id = %s AND corpus_id = %s
        ORDER BY created_at DESC, id
        """
        async with self._pool.connection() as conn:
            cursor = await conn.execute(sql, (tenant_id, corpus_id))
            rows = await cursor.fetchall()
        return [Document.from_row(row) for row in rows]

    async def find_corpus_by_name(self, tenant_id: UUID, name: str) -> Corpus | None:
        sql = (
            f"SELECT {CORPUS_COLUMNS} FROM corpus "
            "WHERE tenant_id = %s AND name = %s"
        )
        async with self._pool.connection() as conn:
            cursor = await conn.execute(sql, (tenant_id, name))
            row = await cursor.fetchone()
        return Corpus.from_row(row) if row is not None else None

    async def get_corpus(self, tenant_id: UUID, corpus_id: UUID) -> Corpus | None:
        sql = f"SELECT {CORPUS_COLUMNS} FROM corpus WHERE tenant_id = %s AND id = %s"
        async with self._pool.connection() as conn:
            cursor = await conn.execute(sql, (tenant_id, corpus_id))
            row = await cursor.fetchone()
        return Corpus.from_row(row) if row is not None else None

    async def create_corpus(self, corpus: Corpus) -> None:
        sql = """
        INSERT INTO corpus (
            id, tenant_id, name, source_type, visibility, allowed_roles, document_count,
            created_at, updated_at
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        """
        async with self._pool.connection() as conn:
            await conn.execute(
                sql,
                (
                    corpus.id,
                    corpus.tenant_id,
                    corpus.name,
                    corpus.source_type.value,
                    corpus.visibility.value,
                    list(corpus.allowed_roles),
                    corpus.document_count,
                    corpus.created_at,
                    corpus.updated_at,
                ),
            )

    async def update_corpus_count(
        self, tenant_id: UUID, corpus_id: UUID, count: int, now: datetime
    ) -> None:
        sql = """
        UPDATE corpus SET document_count = %s, updated_at = %s
        WHERE tenant_id = %s AND id = %s
        """
        async with self._pool.connection() as conn:
            await conn.execute(sql, (count, now, tenant_id, corpus_id))

    async def count_indexed_documents(self, tenant_id: UUID, corpus_id: UUID) -> int:
        sql = """
        SELECT count(*) AS total FROM document
        WHERE tenant_id = %s AND corpus_id = %s AND status = 'indexed'
        """
        async with self._pool.connection() as conn:
            cursor = await conn.execute(sql, (tenant_id, corpus_id))
            row = await cursor.fetchone()
        return int(row["total"]) if row is not None else 0

    async def find_document_by_hash(
        self, tenant_id: UUID, corpus_id: UUID, file_hash: str
    ) -> Document | None:
        sql = f"""
        SELECT {DOCUMENT_COLUMNS} FROM document
        WHERE tenant_id = %s AND corpus_id = %s AND file_hash = %s
        """
        async with self._pool.connection() as conn:
            cursor = await conn.execute(sql, (tenant_id, corpus_id, file_hash))
            row = await cursor.fetchone()
        return Document.from_row(row) if row is not None else None

    async def get_document(self, tenant_id: UUID, document_id: UUID) -> Document | None:
        sql = f"""
        SELECT {DOCUMENT_COLUMNS} FROM document
        WHERE tenant_id = %s AND id = %s
        """
        async with self._pool.connection() as conn:
            cursor = await conn.execute(sql, (tenant_id, document_id))
            row = await cursor.fetchone()
        return Document.from_row(row) if row is not None else None

    async def find_documents_by_identity(
        self, tenant_id: UUID, corpus_id: UUID, identifier: str | None, title: str
    ) -> list[Document]:
        if identifier:
            sql = f"""
            SELECT {DOCUMENT_COLUMNS} FROM document
            WHERE tenant_id = %s AND corpus_id = %s AND status <> 'archived' AND identifier = %s
            ORDER BY version DESC, id
            """
            params: tuple[Any, ...] = (tenant_id, corpus_id, identifier)
        else:
            sql = f"""
            SELECT {DOCUMENT_COLUMNS} FROM document
            WHERE tenant_id = %s AND corpus_id = %s AND status <> 'archived' AND title = %s
            ORDER BY version DESC, id
            """
            params = (tenant_id, corpus_id, title)
        async with self._pool.connection() as conn:
            cursor = await conn.execute(sql, params)
            rows = await cursor.fetchall()
        return [Document.from_row(row) for row in rows]

    async def find_documents_by_identifier(
        self, tenant_id: UUID, identifier: str, corpus_name: str | None
    ) -> list[Document]:
        clauses = ["d.tenant_id = %s", "d.identifier = %s"]
        params: list[Any] = [tenant_id, identifier]
        if corpus_name:
            clauses.append("co.name = %s")
            params.append(corpus_name)
        sql = f"""
        SELECT {', '.join(f'd.{column.strip()}' for column in DOCUMENT_COLUMNS.split(','))}
        FROM document d
        JOIN corpus co ON co.id = d.corpus_id AND co.tenant_id = d.tenant_id
        WHERE {' AND '.join(clauses)}
        ORDER BY d.version DESC, d.id
        """
        async with self._pool.connection() as conn:
            cursor = await conn.execute(sql, params)
            rows = await cursor.fetchall()
        return [Document.from_row(row) for row in rows]

    async def create_document(self, document: Document) -> None:
        sql = """
        INSERT INTO document (
            id, tenant_id, corpus_id, title, authors, year, identifier, source_url, object_key,
            file_hash, status, version, metadata, created_at, updated_at
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s)
        """
        async with self._pool.connection() as conn:
            await conn.execute(
                sql,
                (
                    document.id,
                    document.tenant_id,
                    document.corpus_id,
                    document.title,
                    document.authors,
                    document.year,
                    document.identifier,
                    document.source_url,
                    document.object_key,
                    document.file_hash,
                    document.status,
                    document.version,
                    self._json(document.metadata),
                    document.created_at,
                    document.updated_at,
                ),
            )

    async def update_document(
        self,
        tenant_id: UUID,
        document_id: UUID,
        status: str,
        metadata: dict[str, Any],
        title: str | None,
        now: datetime,
    ) -> None:
        sql = """
        UPDATE document
        SET status = %s, metadata = %s::jsonb, title = COALESCE(%s, title), updated_at = %s
        WHERE tenant_id = %s AND id = %s
        """
        async with self._pool.connection() as conn:
            await conn.execute(
                sql, (status, self._json(metadata), title, now, tenant_id, document_id)
            )

    async def archive_documents(
        self, tenant_id: UUID, document_ids: Sequence[UUID], now: datetime
    ) -> int:
        if not document_ids:
            return 0
        sql = """
        UPDATE document SET status = 'archived', updated_at = %s
        WHERE tenant_id = %s AND id = ANY(%s::uuid[]) AND status <> 'archived'
        """
        async with self._pool.connection() as conn:
            cursor = await conn.execute(sql, (now, tenant_id, list(document_ids)))
            return cursor.rowcount

    async def replace_chunks(
        self, tenant_id: UUID, document_id: UUID, chunks: Sequence[ChunkRecord]
    ) -> None:
        delete_sql = "DELETE FROM chunk WHERE tenant_id = %s AND document_id = %s"
        insert_sql = """
        INSERT INTO chunk (
            id, tenant_id, document_id, corpus_id, chunk_index, content, locator, token_count,
            embedding, embedding_model, tsv, metadata, created_at
        ) VALUES (
            %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s::vector, %s,
            to_tsvector('simple', %s), %s::jsonb, %s
        )
        """
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute(delete_sql, (tenant_id, document_id))
            for chunk in chunks:
                await conn.execute(
                    insert_sql,
                    (
                        chunk.id,
                        chunk.tenant_id,
                        chunk.document_id,
                        chunk.corpus_id,
                        chunk.chunk_index,
                        chunk.content,
                        self._json(chunk.locator.to_dict()),
                        chunk.token_count,
                        self._vector_literal(chunk.embedding),
                        chunk.embedding_model,
                        SearchTokenizer.document_text(chunk.content),
                        self._json(chunk.metadata),
                        chunk.created_at,
                    ),
                )

    async def list_pending_documents(self, limit: int) -> list[Document]:
        sql = f"""
        SELECT {DOCUMENT_COLUMNS} FROM document
        WHERE status = 'pending'
        ORDER BY created_at, id
        LIMIT %s
        """
        async with self._pool.connection() as conn:
            cursor = await conn.execute(sql, (limit,))
            rows = await cursor.fetchall()
        return [Document.from_row(row) for row in rows]

    async def search(
        self,
        tenant_id: UUID,
        role: str | None,
        criteria: SearchCriteria,
        query_embedding: Sequence[float],
        candidate_limit: int,
        min_similarity: float = 0.0,
    ) -> list[RetrievedChunk]:
        vector_literal = self._vector_literal(query_embedding)
        where_params: list[Any] = []
        where_sql = self._search_where(tenant_id, role, criteria, where_params)
        vector_sql = f"""
        SELECT {CHUNK_COLUMNS}, {JOIN_COLUMNS}, (ch.embedding <=> %s::vector) AS distance
        {FROM_JOIN}
        WHERE {where_sql} AND ch.embedding IS NOT NULL
          AND (ch.embedding <=> %s::vector) <= %s
        ORDER BY ch.embedding <=> %s::vector, ch.id
        LIMIT %s
        """
        merged: dict[UUID, dict[str, Any]] = {}
        async with self._pool.connection() as conn:
            cursor = await conn.execute(
                vector_sql,
                [
                    vector_literal,
                    *where_params,
                    vector_literal,
                    1.0 - min_similarity,
                    vector_literal,
                    candidate_limit,
                ],
            )
            for rank, row in enumerate(await cursor.fetchall(), start=1):
                entry = merged.setdefault(
                    row["id"],
                    {"row": row, "vector_rank": None, "lexical_rank": None,
                     "vector_score": None, "lexical_score": None},
                )
                entry["vector_rank"] = rank
                entry["vector_score"] = 1.0 - float(row["distance"])
            tsquery = SearchTokenizer.tsquery(criteria.query)
            if tsquery is not None:
                lexical_sql = f"""
                SELECT {CHUNK_COLUMNS}, {JOIN_COLUMNS},
                       ts_rank(ch.tsv, to_tsquery('simple', %s)) AS lex_score
                {FROM_JOIN}
                WHERE {where_sql} AND ch.tsv @@ to_tsquery('simple', %s)
                ORDER BY lex_score DESC, ch.id
                LIMIT %s
                """
                cursor = await conn.execute(
                    lexical_sql, [tsquery, *where_params, tsquery, candidate_limit]
                )
                for rank, row in enumerate(await cursor.fetchall(), start=1):
                    entry = merged.setdefault(
                        row["id"],
                        {"row": row, "vector_rank": None, "lexical_rank": None,
                         "vector_score": None, "lexical_score": None},
                    )
                    entry["lexical_rank"] = rank
                    entry["lexical_score"] = float(row["lex_score"])
        return [
            self._retrieved(entry["row"]).with_ranks(
                vector_rank=entry["vector_rank"],
                lexical_rank=entry["lexical_rank"],
                vector_score=entry["vector_score"],
                lexical_score=entry["lexical_score"],
            )
            for entry in merged.values()
        ]

    async def get_passage(
        self, tenant_id: UUID, role: str | None, passage_id: UUID
    ) -> RetrievedChunk | None:
        sql = f"""
        SELECT {CHUNK_COLUMNS}, {JOIN_COLUMNS}
        {FROM_JOIN}
        WHERE ch.id = %s
          AND ch.tenant_id = %s
          AND d.status = 'indexed'
          AND (
              co.visibility = 'tenant'
              OR (co.visibility = 'restricted' AND %s = ANY(co.allowed_roles))
          )
        """
        async with self._pool.connection() as conn:
            cursor = await conn.execute(sql, (passage_id, tenant_id, role or ""))
            row = await cursor.fetchone()
        return self._retrieved(row) if row is not None else None

    async def record_retrieval(self, entry: RetrievalLogEntry) -> None:
        sql = """
        INSERT INTO retrieval_log (
            id, tenant_id, query, filters, top_k, scores, fallback, duration_ms, created_at
        ) VALUES (%s, %s, %s, %s::jsonb, %s, %s::jsonb, %s, %s, %s)
        """
        async with self._pool.connection() as conn:
            await conn.execute(
                sql,
                (
                    entry.id,
                    entry.tenant_id,
                    entry.query,
                    self._json(entry.filters),
                    entry.top_k,
                    self._json(entry.scores),
                    entry.fallback,
                    entry.duration_ms,
                    entry.created_at,
                ),
            )

    async def purge_retrieval_log(self, older_than: datetime) -> int:
        sql = "DELETE FROM retrieval_log WHERE created_at < %s"
        async with self._pool.connection() as conn:
            cursor = await conn.execute(sql, (older_than,))
            return cursor.rowcount

    def _search_where(
        self,
        tenant_id: UUID,
        role: str | None,
        criteria: SearchCriteria,
        params: list[Any],
    ) -> str:
        clauses = [
            "ch.tenant_id = %s",
            "d.status = 'indexed'",
            "(co.visibility = 'tenant' OR (co.visibility = 'restricted' "
            "AND %s = ANY(co.allowed_roles)))",
        ]
        params.extend([tenant_id, role or ""])
        if criteria.corpus_ids:
            clauses.append("ch.corpus_id = ANY(%s::uuid[])")
            params.append(list(criteria.corpus_ids))
        if criteria.source_types:
            clauses.append("co.source_type = ANY(%s::text[])")
            params.append([source.value for source in criteria.source_types])
        filters = criteria.filters
        if filters is not None:
            if filters.year_min is not None:
                clauses.append("d.year >= %s")
                params.append(filters.year_min)
            if filters.year_max is not None:
                clauses.append("d.year <= %s")
                params.append(filters.year_max)
            if filters.author:
                clauses.append("d.authors ILIKE %s ESCAPE '\\'")
                params.append(self._like_pattern(filters.author))
            if filters.identifier:
                clauses.append("d.identifier ILIKE %s ESCAPE '\\'")
                params.append(self._like_pattern(filters.identifier))
            if filters.metadata:
                clauses.append("d.metadata @> %s::jsonb")
                params.append(self._json(filters.metadata))
        return " AND ".join(clauses)

    @staticmethod
    def _retrieved(row: dict[str, Any]) -> RetrievedChunk:
        chunk = Chunk.from_row(row)
        document = Document(
            id=row["document_id"],
            tenant_id=row["tenant_id"],
            corpus_id=row["corpus_id"],
            title=row["d_title"],
            authors=row["d_authors"],
            year=row["d_year"],
            identifier=row["d_identifier"],
            source_url=row["d_source_url"],
            object_key=row["d_object_key"],
            file_hash=row["d_file_hash"],
            status=row["d_status"],
            version=int(row["d_version"]),
            metadata=dict(row["d_metadata"] or {}),
            created_at=row["d_created_at"],
            updated_at=row["d_updated_at"],
        )
        corpus = Corpus(
            id=row["corpus_id"],
            tenant_id=row["tenant_id"],
            name=row["c_name"],
            source_type=SourceType(row["c_source_type"]),
            visibility=CorpusVisibility(row["c_visibility"]),
            allowed_roles=tuple(row["c_allowed_roles"] or ()),
            document_count=int(row["c_document_count"]),
            created_at=row["c_created_at"],
            updated_at=row["c_updated_at"],
        )
        return RetrievedChunk(chunk=chunk, document=document, corpus=corpus)

    @staticmethod
    def _like_pattern(query: str) -> str:
        escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return f"%{escaped}%"

    @staticmethod
    def _json(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False)

    @staticmethod
    def _vector_literal(values: Sequence[float]) -> str:
        return "[" + ",".join(f"{float(value):.7f}" for value in values) + "]"
