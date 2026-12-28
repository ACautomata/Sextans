from __future__ import annotations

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
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))",
                ("runtime_context_projection_setup",),
            )
            await conn.execute("CREATE SCHEMA IF NOT EXISTS runtime_checkpoint")
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS runtime_checkpoint.context_projection (
                    storage_seq BIGSERIAL,
                    projection_id UUID PRIMARY KEY,
                    session_id UUID NOT NULL,
                    thread_id TEXT NOT NULL,
                    actor_kind TEXT NOT NULL,
                    actor_id TEXT NOT NULL,
                    from_seq BIGINT NOT NULL,
                    to_seq BIGINT NOT NULL,
                    tail_start_sequence BIGINT NULL,
                    tail_start_message_id TEXT NULL,
                    last_covered_message_id TEXT NULL,
                    covered_count INTEGER NOT NULL,
                    covered_message_ids JSONB NOT NULL,
                    kept_message_ids JSONB NOT NULL,
                    head_opening TEXT NOT NULL,
                    content_text TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    algorithm_version TEXT NOT NULL,
                    trigger_source TEXT NOT NULL CHECK (trigger_source IN ('auto', 'manual')),
                    token_count INTEGER NOT NULL,
                    tokens_before INTEGER NOT NULL,
                    tokens_after INTEGER NOT NULL,
                    replaced_record_ids UUID[] NOT NULL DEFAULT '{}',
                    audit_metadata JSONB NOT NULL DEFAULT '{}',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
            """)
            await conn.execute("""
                CREATE INDEX IF NOT EXISTS context_projection_thread_seq_idx
                ON runtime_checkpoint.context_projection (thread_id, storage_seq)
            """)
            await conn.execute("""
                CREATE INDEX IF NOT EXISTS context_projection_session_range_idx
                ON runtime_checkpoint.context_projection (session_id, from_seq, to_seq)
            """)
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS runtime_checkpoint.context_projection_slot (
                    projection_id UUID NOT NULL
                        REFERENCES runtime_checkpoint.context_projection(projection_id),
                    slot_key TEXT NOT NULL,
                    slot_order INTEGER NOT NULL,
                    body TEXT NOT NULL,
                    token_count INTEGER NOT NULL,
                    record_ids UUID[] NOT NULL DEFAULT '{}',
                    from_seq BIGINT NOT NULL,
                    to_seq BIGINT NOT NULL,
                    PRIMARY KEY (projection_id, slot_key)
                )
            """)
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS runtime_checkpoint.context_projection_active (
                    thread_id TEXT PRIMARY KEY,
                    session_id UUID NOT NULL,
                    projection_id UUID NOT NULL
                        REFERENCES runtime_checkpoint.context_projection(projection_id),
                    covered_count INTEGER NOT NULL,
                    to_seq BIGINT NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
            """)
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS runtime_checkpoint.context_compaction_circuit (
                    thread_id TEXT PRIMARY KEY,
                    consecutive_failures INTEGER NOT NULL,
                    circuit_open BOOLEAN NOT NULL,
                    failure_watermark BIGINT NOT NULL DEFAULT 0,
                    failure_input_count BIGINT NOT NULL DEFAULT 0,
                    failure_attempts BIGINT NOT NULL DEFAULT 0,
                    last_reason_code TEXT NOT NULL DEFAULT '',
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
            """)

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

    def __init__(
        self, pool: AsyncConnectionPool, objects: RawObjectStore
    ) -> None:
        self._pool = pool
        self._objects = objects
        self._filter = CanonicalRecordFilter()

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
            records: list[ArchiveRecord] = []
            for row in rows:
                raw = await self._objects.get(row["object_key"])
                RawArchiveSerializer.verify(row["sha256"], raw)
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
                        payload=RawArchiveSerializer.decode(raw),
                        payload_text=raw.decode("utf-8"),
                        sha256=row["sha256"],
                        integrity=row["integrity"],
                        source=row["source"],
                        created_at=row["created_at"],
                        references=tuple(row["record_refs"] or ()),
                    )
                )
        except Exception as exc:
            raise ArchiveUnavailable("canonical content records unavailable") from exc

        id_set = set(wanted_ids)
        call_set = set(wanted_calls)
        selected: list[ArchiveRecord] = []
        for record in records:
            if not self._filter.is_content_record(record, actor_kind, actor_id):
                continue
            call_id = self._filter.tool_call_id(record)
            if record.id in id_set or (
                record.kind == "tool.result"
                and call_id is not None
                and call_id in call_set
                and record.sequence <= to_seq
            ):
                selected.append(record)
        selected.sort(key=lambda item: (item.sequence, str(item.id)))
        return selected
