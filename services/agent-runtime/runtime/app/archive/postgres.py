from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool
from sextans.common import RawArchiveSerializer
from sextans.common.search import CjkBigramTokenizer

from runtime.app.archive.capacity import ArchiveCapacityPolicy, ObjectCapacityExceeded
from runtime.app.archive.model import (
    ArchiveActor,
    ArchiveAppendResult,
    ArchiveDraft,
    ArchiveRecord,
    ArchiveUnavailable,
)
from runtime.app.archive.storage import MinioArchiveObjectStore

logger = logging.getLogger(__name__)


class PostgresArchiveRecorder:
    """Append-only Postgres metadata with staged, hash-verified permanent objects."""

    _INSERT = """
        INSERT INTO raw_archive_record (
            id, tenant_id, user_id, session_id, run_id, sequence, actor_kind, actor_id, role, kind,
            payload_json, payload_text, object_key, staging_key, sha256, byte_length,
            source, complete, integrity, staged_at, completed_at, created_at,
            correlation_id, causation_id, record_refs
        ) VALUES (
            %(id)s, %(tenant_id)s, %(user_id)s, %(session_id)s, %(run_id)s,
            (SELECT COALESCE(MAX(sequence), 0) + 1 FROM raw_archive_record
             WHERE session_id = %(session_id)s),
            %(actor_kind)s, %(actor_id)s, %(role)s, %(kind)s, NULL, NULL,
            %(object_key)s, %(staging_key)s, %(sha256)s, %(byte_length)s,
            'raw_runtime', FALSE, 'pending', %(now)s, NULL, %(now)s,
            %(correlation_id)s, %(causation_id)s, %(references)s
        )
        ON CONFLICT (id) DO NOTHING
        RETURNING id, sequence, sha256, complete
    """
    _BY_ID = """
        SELECT id, sequence, sha256, complete, completed_at, object_key, staging_key,
               byte_length, source
        FROM raw_archive_record WHERE id = %(id)s
    """
    _SEARCH_INSERT = """
        INSERT INTO session.raw_archive_search_entry (
            record_id, tenant_id, user_id, session_id, actor_kind, actor_id, role, kind,
            sequence, content_text, tsv_bigram, sha256, byte_length, created_at
        ) VALUES (
            %(id)s, %(tenant_id)s, %(user_id)s, %(session_id)s, %(actor_kind)s, %(actor_id)s,
            %(role)s, %(kind)s, %(sequence)s, %(content_text)s, to_tsvector('simple', %(tokens)s),
            %(sha256)s, %(byte_length)s, %(created_at)s
        )
        ON CONFLICT (record_id) DO NOTHING
    """

    def __init__(
        self,
        pool: AsyncConnectionPool,
        objects: MinioArchiveObjectStore,
        capacity: ArchiveCapacityPolicy | None = None,
    ) -> None:
        self._pool = pool
        self._objects = objects
        self._capacity = capacity
        self._tokenizer = CjkBigramTokenizer()

    @staticmethod
    def _keys(draft: ArchiveDraft) -> tuple[str, str]:
        scope = f"{draft.actor.tenant_id}/{draft.actor.session_id}/{draft.id}"
        return (
            f"raw-staging/{scope}/{draft.sha256}.json",
            f"raw/{scope}/{draft.sha256}.json",
        )

    @staticmethod
    def _parameters(draft: ArchiveDraft, staging: str, final: str, now: datetime) -> dict[str, Any]:
        actor = draft.actor
        return {
            "id": draft.id,
            "tenant_id": UUID(actor.tenant_id),
            "user_id": UUID(actor.user_id),
            "session_id": UUID(actor.session_id),
            "run_id": actor.run_id,
            "actor_kind": actor.kind,
            "actor_id": actor.id,
            "role": actor.role,
            "kind": draft.kind,
            "object_key": final,
            "staging_key": staging,
            "sha256": draft.sha256,
            "byte_length": len(draft.payload_bytes),
            "now": now,
            "correlation_id": draft.correlation_id,
            "causation_id": draft.causation_id,
            "references": list(draft.references),
        }

    async def _insert(
        self, connection: AsyncConnection, draft: ArchiveDraft, staging: str, final: str
    ):
        now = datetime.now(UTC)
        async with connection.transaction():
            await connection.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 116))",
                (draft.actor.session_id,),
            )
            cursor = await connection.execute(
                self._INSERT,
                self._parameters(draft, staging, final, now),
            )
            row = await cursor.fetchone()
        if row is None:
            cursor = await connection.execute(self._BY_ID, {"id": draft.id})
            row = await cursor.fetchone()
        if row is None:
            raise ArchiveUnavailable("archive metadata was not persisted")
        if row[2] != draft.sha256:
            raise ArchiveUnavailable("archive identity has a different content hash")
        return row

    async def append(self, draft: ArchiveDraft) -> ArchiveAppendResult:
        staging, final = self._keys(draft)
        try:
            if self._capacity is not None:
                await asyncio.to_thread(
                    self._capacity.before_write, await asyncio.to_thread(self._objects.used_bytes)
                )
            async with self._pool.connection() as connection:
                cursor = await connection.execute(self._BY_ID, {"id": draft.id})
                existing = await cursor.fetchone()
                if existing is not None and existing[3] and existing[4] is not None:
                    await self._verify(existing[5], draft)
                    return ArchiveAppendResult(existing[0], existing[1], existing[2])
                row = existing or await self._insert(connection, draft, staging, final)
            if row[3] and row[4] is not None:
                await self._verify(row[5], draft)
                return ArchiveAppendResult(row[0], row[1], row[2])
            if not row[3]:
                await self._objects.put(staging, draft.payload_bytes, "application/json")
                await self._verify(staging, draft)
                await self._objects.promote(staging, final)
            await self._verify(final, draft)
            async with self._pool.connection() as connection, connection.transaction():
                cursor = await connection.execute(
                    "SELECT * FROM complete_raw_archive_record(%s)", (draft.id,)
                )
                completed = await cursor.fetchone()
            if completed is None:
                raise ArchiveUnavailable("archive completion metadata is missing")
            if draft.kind != "model.request":
                await self._index_search(draft, row[1])
            discard = getattr(self._objects, "discard_staging", None)
            if discard is not None:
                await discard(staging)
            return ArchiveAppendResult(draft.id, row[1], draft.sha256)
        except (ArchiveUnavailable, ObjectCapacityExceeded) as exc:
            if isinstance(exc, ObjectCapacityExceeded):
                raise ArchiveUnavailable("archive capacity fail closed") from exc
            raise
        except Exception as exc:
            raise ArchiveUnavailable("raw archive persistence unavailable") from exc

    async def _index_search(self, draft: ArchiveDraft, sequence: int) -> None:
        """Best-effort derived index write; gaps are logged and filled by backfill."""
        try:
            async with self._pool.connection() as connection, connection.transaction():
                await connection.execute(
                    self._SEARCH_INSERT,
                    {
                        "id": draft.id,
                        "tenant_id": UUID(draft.actor.tenant_id),
                        "user_id": UUID(draft.actor.user_id),
                        "session_id": UUID(draft.actor.session_id),
                        "actor_kind": draft.actor.kind,
                        "actor_id": draft.actor.id,
                        "role": draft.actor.role,
                        "kind": draft.kind,
                        "sequence": sequence,
                        "content_text": draft.payload_text,
                        "tokens": self._tokenizer.document_text(draft.payload_text),
                        "sha256": draft.sha256,
                        "byte_length": len(draft.payload_bytes),
                        "created_at": datetime.now(UTC),
                    },
                )
        except Exception as exc:
            logger.warning(
                "raw archive search index write deferred to backfill record_id=%s: %s",
                draft.id,
                exc,
            )

    async def _verify(self, key: str, draft: ArchiveDraft) -> None:
        raw = await self._objects.get(key)
        try:
            RawArchiveSerializer.verify(draft.sha256, raw)
        except ValueError as exc:
            raise ArchiveUnavailable("archive object hash mismatch") from exc
        if len(raw) != len(draft.payload_bytes):
            raise ArchiveUnavailable("archive object length mismatch")

    async def list_records(self, session_id: UUID) -> list[ArchiveRecord]:
        """Read complete, verified records for adapters resuming durable tool results."""
        query = """
            SELECT id, tenant_id, user_id, session_id, run_id, sequence, actor_kind, actor_id,
                   role, kind, object_key, sha256, source, integrity, created_at, record_refs
            FROM raw_archive_record
            WHERE session_id = %s AND complete = TRUE AND completed_at IS NOT NULL
            ORDER BY sequence
        """
        try:
            async with self._pool.connection() as connection:
                cursor = await connection.execute(query, (session_id,))
                rows = await cursor.fetchall()
            records = []
            for row in rows:
                raw = await self._objects.get(row[10])
                RawArchiveSerializer.verify(row[11], raw)
                payload_text = raw.decode("utf-8")
                records.append(
                    ArchiveRecord(
                        id=row[0],
                        sequence=row[5],
                        actor=ArchiveActor(
                            tenant_id=str(row[1]),
                            user_id=str(row[2]),
                            session_id=str(row[3]),
                            run_id=row[4],
                            kind=row[6],
                            id=row[7],
                            role=row[8],
                        ),
                        kind=row[9],
                        payload=RawArchiveSerializer.decode(raw),
                        payload_text=payload_text,
                        sha256=row[11],
                        integrity=row[13],
                        source=row[12],
                        created_at=row[14],
                        references=tuple(row[15] or ()),
                    )
                )
            return records
        except ArchiveUnavailable:
            raise
        except Exception as exc:
            raise ArchiveUnavailable("raw archive records unavailable") from exc
