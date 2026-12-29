from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Sequence
from typing import Any
from uuid import UUID

from psycopg.rows import dict_row, tuple_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool
from sextans.common import RawArchiveSerializer

from runtime.app.archive.model import ArchiveActor, ArchiveRecord, ArchiveUnavailable
from runtime.app.archive.repository import RawObjectStore
from runtime.app.compaction.model import (
    CanonicalRecordFilter,
    CompactionCircuit,
    ContextProjection,
    ProjectionSlot,
)
from runtime.app.compaction.ports import (
    ArchiveSequenceLookup,
    CanonicalContentReader,
)
from runtime.app.compaction_migrations import PostgresProjectionMigrator


class PostgresProjectionRepository:
    """SQL adapter storing append-only projections, slots and active pointers."""

    _COLUMN_NAMES = (
        "projection_id", "session_id", "thread_id", "actor_kind", "actor_id",
        "from_seq", "to_seq", "tail_start_sequence", "tail_start_message_id",
        "last_covered_message_id", "covered_message_ids", "kept_message_ids",
        "head_opening", "content_text", "content_hash", "algorithm_version",
        "trigger_source", "token_count", "tokens_before", "tokens_after",
        "replaced_record_ids", "audit_metadata",
    )
    _COLUMNS = ", ".join(_COLUMN_NAMES)

    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool

    async def setup(self) -> None:
        await PostgresProjectionMigrator(self._pool).migrate()

    async def save_candidate(
        self,
        projection: ContextProjection,
        slots: tuple[ProjectionSlot, ...],
    ) -> ContextProjection:
        params: dict[str, Any] = {
            "projection_id": projection.projection_id,
            "session_id": projection.session_id,
            "thread_id": projection.thread_id,
            "actor_kind": projection.actor_kind,
            "actor_id": projection.actor_id,
            "from_seq": projection.from_seq,
            "to_seq": projection.to_seq,
            "tail_start_sequence": projection.tail_start_sequence,
            "tail_start_message_id": projection.tail_start_message_id,
            "last_covered_message_id": projection.last_covered_message_id,
            "covered_count": projection.covered_count,
            "covered_message_ids": Jsonb(list(projection.covered_message_ids)),
            "kept_message_ids": Jsonb(list(projection.kept_message_ids)),
            "head_opening": projection.head_opening,
            "content_text": projection.content_text,
            "content_hash": projection.content_hash,
            "algorithm_version": projection.algorithm_version,
            "trigger_source": projection.trigger_source,
            "token_count": projection.token_count,
            "tokens_before": projection.tokens_before,
            "tokens_after": projection.tokens_after,
            "replaced_record_ids": list(projection.replaced_record_ids),
            "audit_metadata": Jsonb(projection.audit_metadata),
        }
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute(
                """
                INSERT INTO runtime_checkpoint.context_projection (
                    projection_id, session_id, thread_id, actor_kind, actor_id,
                    from_seq, to_seq, tail_start_sequence, tail_start_message_id,
                    last_covered_message_id, covered_count, covered_message_ids,
                    kept_message_ids, head_opening, content_text, content_hash,
                    algorithm_version, trigger_source, token_count, tokens_before,
                    tokens_after, replaced_record_ids, audit_metadata
                ) VALUES (
                    %(projection_id)s, %(session_id)s, %(thread_id)s, %(actor_kind)s,
                    %(actor_id)s, %(from_seq)s, %(to_seq)s, %(tail_start_sequence)s,
                    %(tail_start_message_id)s, %(last_covered_message_id)s,
                    %(covered_count)s, %(covered_message_ids)s, %(kept_message_ids)s,
                    %(head_opening)s, %(content_text)s, %(content_hash)s,
                    %(algorithm_version)s, %(trigger_source)s, %(token_count)s,
                    %(tokens_before)s, %(tokens_after)s, %(replaced_record_ids)s,
                    %(audit_metadata)s
                )
                ON CONFLICT (projection_id) DO NOTHING
                """,
                params,
            )
            for slot in slots:
                await conn.execute(
                    """
                    INSERT INTO runtime_checkpoint.context_projection_slot (
                        projection_id, slot_key, slot_order, body, token_count,
                        record_ids, from_seq, to_seq
                    ) VALUES (
                        %(projection_id)s, %(slot_key)s, %(slot_order)s, %(body)s,
                        %(token_count)s, %(record_ids)s, %(from_seq)s, %(to_seq)s
                    )
                    ON CONFLICT (projection_id, slot_key) DO NOTHING
                    """,
                    {
                        "projection_id": projection.projection_id,
                        "slot_key": slot.slot_key,
                        "slot_order": slot.slot_order,
                        "body": slot.body,
                        "token_count": slot.token_count,
                        "record_ids": list(slot.record_ids),
                        "from_seq": slot.from_seq,
                        "to_seq": slot.to_seq,
                    },
                )
        stored = await self.get_projection(projection.projection_id)
        if stored is None:
            raise RuntimeError(
                f"projection {projection.projection_id} was not persisted"
            )
        return stored

    async def get_projection(self, projection_id: UUID) -> ContextProjection | None:
        async with self._pool.connection() as conn:
            cursor = await conn.cursor(row_factory=dict_row).execute(
                f"SELECT {self._COLUMNS} FROM runtime_checkpoint.context_projection "
                "WHERE projection_id = %(projection_id)s",
                {"projection_id": projection_id},
            )
            row = await cursor.fetchone()
        return self._from_row(row) if row is not None else None

    async def get_active(self, thread_id: str) -> ContextProjection | None:
        async with self._pool.connection() as conn:
            cursor = await conn.cursor(row_factory=dict_row).execute(
                f"SELECT {self._qualified_columns('p')} "
                "FROM runtime_checkpoint.context_projection_active a "
                "JOIN runtime_checkpoint.context_projection p "
                "ON p.projection_id = a.projection_id "
                "WHERE a.thread_id = %(thread_id)s",
                {"thread_id": thread_id},
            )
            row = await cursor.fetchone()
        return self._from_row(row) if row is not None else None

    async def activate(self, thread_id: str, projection_id: UUID) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                """
                INSERT INTO runtime_checkpoint.context_projection_active (
                    thread_id, session_id, projection_id, covered_count, to_seq, updated_at
                )
                SELECT %(thread_id)s, p.session_id, p.projection_id,
                       p.covered_count, p.to_seq, now()
                FROM runtime_checkpoint.context_projection p
                WHERE p.projection_id = %(projection_id)s
                ON CONFLICT (thread_id) DO UPDATE SET
                    projection_id = EXCLUDED.projection_id,
                    covered_count = EXCLUDED.covered_count,
                    to_seq = EXCLUDED.to_seq,
                    updated_at = now()
                WHERE context_projection_active.covered_count <= EXCLUDED.covered_count
                  AND context_projection_active.to_seq <= EXCLUDED.to_seq
                """,
                {"thread_id": thread_id, "projection_id": projection_id},
            )

    async def restore_previous_active(
        self,
        thread_id: str,
        projection_id: UUID,
        previous: ContextProjection | None,
    ) -> None:
        async with self._pool.connection() as conn, conn.transaction():
            if previous is None:
                await conn.execute(
                    """
                        DELETE FROM runtime_checkpoint.context_projection_active
                        WHERE thread_id = %(thread_id)s
                          AND projection_id = %(projection_id)s
                        """,
                    {"thread_id": thread_id, "projection_id": projection_id},
                )
            else:
                await conn.execute(
                    """
                        UPDATE runtime_checkpoint.context_projection_active AS cur
                        SET projection_id = %(previous_id)s,
                            covered_count = prev.covered_count,
                            to_seq = prev.to_seq,
                            updated_at = now()
                        FROM runtime_checkpoint.context_projection AS prev
                        WHERE cur.thread_id = %(thread_id)s
                          AND cur.projection_id = %(projection_id)s
                          AND prev.projection_id = %(previous_id)s
                        """,
                    {
                        "thread_id": thread_id,
                        "projection_id": projection_id,
                        "previous_id": previous.projection_id,
                    },
                )

    async def list_projections(self, thread_id: str) -> list[ContextProjection]:
        async with self._pool.connection() as conn:
            cursor = await conn.cursor(row_factory=dict_row).execute(
                f"SELECT {self._COLUMNS} FROM runtime_checkpoint.context_projection "
                "WHERE thread_id = %(thread_id)s ORDER BY storage_seq ASC",
                {"thread_id": thread_id},
            )
            rows = await cursor.fetchall()
        return [self._from_row(row) for row in rows]

    async def slots_for(self, projection_id: UUID) -> tuple[ProjectionSlot, ...]:
        async with self._pool.connection() as conn:
            cursor = await conn.cursor(row_factory=dict_row).execute(
                "SELECT slot_key, slot_order, body, token_count, record_ids, "
                "from_seq, to_seq "
                "FROM runtime_checkpoint.context_projection_slot "
                "WHERE projection_id = %(projection_id)s ORDER BY slot_order ASC",
                {"projection_id": projection_id},
            )
            rows = await cursor.fetchall()
        return tuple(
            ProjectionSlot(
                slot_key=row["slot_key"],
                slot_order=int(row["slot_order"]),
                body=row["body"],
                token_count=int(row["token_count"]),
                record_ids=tuple(row["record_ids"] or ()),
                from_seq=int(row["from_seq"]),
                to_seq=int(row["to_seq"]),
            )
            for row in rows
        )

    async def load_circuit(self, thread_id: str) -> CompactionCircuit | None:
        async with self._pool.connection() as conn:
            cursor = await conn.cursor(row_factory=dict_row).execute(
                "SELECT thread_id, consecutive_failures, circuit_open, "
                "failure_watermark, failure_input_count, failure_attempts, "
                "last_reason_code "
                "FROM runtime_checkpoint.context_compaction_circuit "
                "WHERE thread_id = %(thread_id)s",
                {"thread_id": thread_id},
            )
            row = await cursor.fetchone()
        if row is None:
            return None
        return CompactionCircuit(
            thread_id=row["thread_id"],
            consecutive_failures=int(row["consecutive_failures"]),
            circuit_open=bool(row["circuit_open"]),
            failure_watermark=int(row["failure_watermark"]),
            failure_input_count=int(row["failure_input_count"]),
            failure_attempts=int(row["failure_attempts"]),
            last_reason_code=row["last_reason_code"],
        )

    async def save_circuit(self, circuit: CompactionCircuit) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                """
                INSERT INTO runtime_checkpoint.context_compaction_circuit (
                    thread_id, consecutive_failures, circuit_open, failure_watermark,
                    failure_input_count, failure_attempts, last_reason_code, updated_at
                ) VALUES (
                    %(thread_id)s, %(consecutive_failures)s, %(circuit_open)s,
                    %(failure_watermark)s, %(failure_input_count)s,
                    %(failure_attempts)s, %(last_reason_code)s, now()
                )
                ON CONFLICT (thread_id) DO UPDATE SET
                    consecutive_failures = EXCLUDED.consecutive_failures,
                    circuit_open = EXCLUDED.circuit_open,
                    failure_watermark = EXCLUDED.failure_watermark,
                    failure_input_count = EXCLUDED.failure_input_count,
                    failure_attempts = EXCLUDED.failure_attempts,
                    last_reason_code = EXCLUDED.last_reason_code,
                    updated_at = now()
                """,
                {
                    "thread_id": circuit.thread_id,
                    "consecutive_failures": circuit.consecutive_failures,
                    "circuit_open": circuit.circuit_open,
                    "failure_watermark": circuit.failure_watermark,
                    "failure_input_count": circuit.failure_input_count,
                    "failure_attempts": circuit.failure_attempts,
                    "last_reason_code": circuit.last_reason_code,
                },
            )

    @staticmethod
    def _qualified_columns(alias: str) -> str:
        return ", ".join(
            f"{alias}.{name}" for name in PostgresProjectionRepository._COLUMN_NAMES
        )

    @staticmethod
    def _from_row(row: dict[str, Any]) -> ContextProjection:
        return ContextProjection(
            projection_id=row["projection_id"],
            session_id=row["session_id"],
            thread_id=row["thread_id"],
            actor_kind=row["actor_kind"],
            actor_id=row["actor_id"],
            from_seq=int(row["from_seq"]),
            to_seq=int(row["to_seq"]),
            tail_start_sequence=(
                int(row["tail_start_sequence"])
                if row["tail_start_sequence"] is not None
                else None
            ),
            tail_start_message_id=row["tail_start_message_id"],
            last_covered_message_id=row["last_covered_message_id"],
            covered_message_ids=tuple(row["covered_message_ids"] or ()),
            kept_message_ids=tuple(row["kept_message_ids"] or ()),
            head_opening=row["head_opening"],
            content_text=row["content_text"],
            content_hash=row["content_hash"],
            algorithm_version=row["algorithm_version"],
            trigger_source=row["trigger_source"],
            token_count=int(row["token_count"]),
            tokens_before=int(row["tokens_before"]),
            tokens_after=int(row["tokens_after"]),
            replaced_record_ids=tuple(row["replaced_record_ids"] or ()),
            audit_metadata=dict(row["audit_metadata"] or {}),
        )


class PostgresSessionExistenceLookup:
    """Checks session.session existence and tenant ownership via read grant."""

    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool

    async def exists(self, session_id: UUID, tenant_id: UUID) -> bool:
        async with self._pool.connection() as conn:
            cursor = await conn.cursor(row_factory=tuple_row).execute(
                "SELECT 1 FROM session WHERE id = %s AND tenant_id = %s LIMIT 1",
                (session_id, tenant_id),
            )
            row = await cursor.fetchone()
        return row is not None


class PostgresArchiveSequenceLookup(ArchiveSequenceLookup):
    """Metadata-only archive sequence lookup over session.raw_archive_record."""

    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool

    async def sequences_for(
        self,
        session_id: UUID,
        record_ids: Sequence[UUID],
        *,
        actor_kind: str,
        actor_id: str,
    ) -> dict[UUID, int]:
        wanted = list(dict.fromkeys(record_ids))
        if not wanted:
            return {}
        async with self._pool.connection() as conn:
            cursor = await conn.cursor(row_factory=tuple_row).execute(
                """
                SELECT id, sequence FROM session.raw_archive_record
                WHERE session_id = %s AND actor_kind = %s AND actor_id = %s
                  AND kind <> 'model.request' AND id = ANY(%s)
                """,
                (session_id, actor_kind, actor_id, wanted),
            )
            rows = await cursor.fetchall()
        return {row[0]: int(row[1]) for row in rows}


class PostgresArchiveContentReader(CanonicalContentReader):
    """Reads full canonical payloads from Postgres metadata plus verified objects."""

    _OBJECT_CACHE_MAX_ITEMS = 512
    _OBJECT_CACHE_MAX_CHARS = 32_000_000
    _FETCH_CONCURRENCY = 8

    def __init__(
        self, pool: AsyncConnectionPool, objects: RawObjectStore
    ) -> None:
        self._pool = pool
        self._objects = objects
        self._filter = CanonicalRecordFilter()
        self._object_cache: OrderedDict[
            tuple[str, str], tuple[Any, str]
        ] = OrderedDict()
        self._object_cache_chars = 0

    async def content_records(
        self,
        session_id: UUID,
        *,
        actor_kind: str,
        actor_id: str,
        record_ids: Sequence[UUID],
        tool_call_ids: Sequence[str],
        to_seq: int,
    ) -> list[ArchiveRecord]:
        wanted_ids = list(dict.fromkeys(record_ids))
        wanted_calls = list(dict.fromkeys(tool_call_ids))
        if not wanted_ids and not wanted_calls:
            return []
        query = """
            SELECT id, tenant_id, user_id, session_id, run_id, sequence, actor_kind, actor_id,
                   role, kind, object_key, sha256, source, integrity, created_at, record_refs
            FROM session.raw_archive_record
            WHERE session_id = %(session_id)s
              AND actor_kind = %(actor_kind)s AND actor_id = %(actor_id)s
              AND complete = TRUE AND completed_at IS NOT NULL
              AND kind IN ('user.input', 'message.input', 'tool.result', 'model.response')
              AND (
                  id = ANY(CAST(%(record_ids)s AS uuid[]))
                  OR (
                      kind = 'tool.result'
                      AND correlation_id = ANY(CAST(%(tool_call_ids)s AS text[]))
                      AND sequence <= %(to_seq)s
                  )
              )
            ORDER BY sequence ASC
        """
        try:
            async with self._pool.connection() as conn:
                cursor = await conn.cursor(row_factory=dict_row).execute(
                    query,
                    {
                        "session_id": session_id,
                        "actor_kind": actor_kind,
                        "actor_id": actor_id,
                        "record_ids": wanted_ids,
                        "tool_call_ids": wanted_calls,
                        "to_seq": to_seq,
                    },
                )
                rows = await cursor.fetchall()
            payloads: dict[tuple[str, str], tuple[Any, str]] = {}
            missing: dict[tuple[str, str], str] = {}
            for row in rows:
                cache_key = (row["object_key"], row["sha256"])
                cached = self._cached_object(cache_key)
                if cached is not None:
                    payloads[cache_key] = cached
                else:
                    missing.setdefault(cache_key, row["object_key"])
            missing_keys = list(missing)
            for start in range(0, len(missing_keys), self._FETCH_CONCURRENCY):
                batch_keys = missing_keys[start : start + self._FETCH_CONCURRENCY]
                fetched = await asyncio.gather(
                    *(self._objects.get(missing[key]) for key in batch_keys),
                    return_exceptions=True,
                )
                for key, raw_result in zip(batch_keys, fetched, strict=True):
                    if isinstance(raw_result, BaseException):
                        raise raw_result
                    raw = raw_result
                    RawArchiveSerializer.verify(key[1], raw)
                    value = (RawArchiveSerializer.decode(raw), raw.decode("utf-8"))
                    self._store_object(key, value)
                    payloads[key] = value
            records: list[ArchiveRecord] = []
            for row in rows:
                payload, payload_text = payloads[(row["object_key"], row["sha256"])]
                records.append(
                    ArchiveRecord(
                        id=row["id"],
                        sequence=int(row["sequence"]),
                        actor=ArchiveActor(
                            tenant_id=str(row["tenant_id"]),
                            user_id=str(row["user_id"]),
                            session_id=str(row["session_id"]),
                            run_id=row["run_id"],
                            kind=row["actor_kind"],
                            id=row["actor_id"],
                            role=row["role"],
                        ),
                        kind=row["kind"],
                        payload=payload,
                        payload_text=payload_text,
                        sha256=row["sha256"],
                        integrity=row["integrity"],
                        source=row["source"],
                        created_at=row["created_at"],
                        references=tuple(row["record_refs"] or ()),
                    )
                )
        except Exception as exc:
            raise ArchiveUnavailable("canonical content records unavailable") from exc

        return self._filter.select_content(
            records,
            actor_kind=actor_kind,
            actor_id=actor_id,
            record_ids=wanted_ids,
            tool_call_ids=wanted_calls,
            to_seq=to_seq,
        )

    def _cached_object(
        self, key: tuple[str, str]
    ) -> tuple[Any, str] | None:
        value = self._object_cache.get(key)
        if value is not None:
            self._object_cache.move_to_end(key)
        return value

    def _store_object(
        self, key: tuple[str, str], value: tuple[Any, str]
    ) -> None:
        # Archive objects are immutable once content-addressed by sha256, so
        # verified decoded payloads can be reused across incremental compactions.
        previous = self._object_cache.pop(key, None)
        if previous is not None:
            self._object_cache_chars -= len(previous[1])
        self._object_cache[key] = value
        self._object_cache_chars += len(value[1])
        while self._object_cache and (
            len(self._object_cache) > self._OBJECT_CACHE_MAX_ITEMS
            or self._object_cache_chars > self._OBJECT_CACHE_MAX_CHARS
        ):
            _, evicted = self._object_cache.popitem(last=False)
            self._object_cache_chars -= len(evicted[1])
