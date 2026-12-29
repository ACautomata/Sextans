from __future__ import annotations

from dataclasses import dataclass

from psycopg import AsyncConnection
from psycopg.rows import tuple_row
from psycopg_pool import AsyncConnectionPool


@dataclass(frozen=True)
class ProjectionMigrationStep:
    """One reversible, versioned schema migration for runtime projection tables."""

    version: int
    name: str
    up_sql: tuple[str, ...]
    down_sql: tuple[str, ...]


PROJECTION_MIGRATIONS: tuple[ProjectionMigrationStep, ...] = (
    ProjectionMigrationStep(
        version=1,
        name="create_context_projection_tables",
        up_sql=(
            ("""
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
            """),
            ("""
                CREATE INDEX IF NOT EXISTS context_projection_thread_seq_idx
                ON runtime_checkpoint.context_projection (thread_id, storage_seq)
            """),
            ("""
                CREATE INDEX IF NOT EXISTS context_projection_session_range_idx
                ON runtime_checkpoint.context_projection (session_id, from_seq, to_seq)
            """),
            ("""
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
            """),
            ("""
                CREATE TABLE IF NOT EXISTS runtime_checkpoint.context_projection_active (
                    thread_id TEXT PRIMARY KEY,
                    session_id UUID NOT NULL,
                    projection_id UUID NOT NULL
                        REFERENCES runtime_checkpoint.context_projection(projection_id),
                    covered_count INTEGER NOT NULL,
                    to_seq BIGINT NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
            """),
            ("""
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
            """),
        ),
        down_sql=(
            "DROP TABLE IF EXISTS runtime_checkpoint.context_projection_slot",
            "DROP TABLE IF EXISTS runtime_checkpoint.context_projection_active",
            "DROP TABLE IF EXISTS runtime_checkpoint.context_compaction_circuit",
            "DROP TABLE IF EXISTS runtime_checkpoint.context_projection",
        ),
    ),
    ProjectionMigrationStep(
        version=2,
        name="add_context_projection_version_window_index",
        up_sql=(
            "CREATE INDEX IF NOT EXISTS context_projection_thread_algo_seq_idx "
            "ON runtime_checkpoint.context_projection (thread_id, algorithm_version, to_seq)",
        ),
        down_sql=(
            "DROP INDEX IF EXISTS runtime_checkpoint.context_projection_thread_algo_seq_idx",
        ),
    ),
)


class PostgresProjectionMigrator:
    """Applies and rolls back ledger-tracked projection migrations in runtime_checkpoint."""

    _LEDGER_TABLE = "runtime_checkpoint.context_projection_migration"
    _LOCK_KEY = "runtime_context_projection_migrations"
    _LEDGER_DDL = (
        "CREATE TABLE IF NOT EXISTS runtime_checkpoint.context_projection_migration ("
        "version INTEGER PRIMARY KEY, "
        "name TEXT NOT NULL, "
        "applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"
    )

    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool

    @staticmethod
    def known_versions() -> tuple[int, ...]:
        return tuple(step.version for step in PROJECTION_MIGRATIONS)

    async def _ensure_ledger_and_lock(self, conn: AsyncConnection) -> None:
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))", (self._LOCK_KEY,)
        )
        await conn.execute("CREATE SCHEMA IF NOT EXISTS runtime_checkpoint")
        await conn.execute(self._LEDGER_DDL)

    async def applied_versions(self) -> list[int]:
        async with (
            self._pool.connection() as conn,
            conn.transaction(),
            conn.cursor(row_factory=tuple_row) as cursor,
        ):
            await self._ensure_ledger_and_lock(conn)
            await cursor.execute(
                f"SELECT version FROM {self._LEDGER_TABLE} ORDER BY version"
            )
            return [int(row[0]) for row in await cursor.fetchall()]

    async def migrate(self, target: int | None = None) -> list[int]:
        steps = {step.version: step for step in PROJECTION_MIGRATIONS}
        if target is None:
            target_version = max(steps)
        else:
            target_version = self._validate_int(target, "target")
            if target_version not in steps:
                raise ValueError(
                    f"unknown projection migration target version {target_version!r}"
                )
        for step in sorted(PROJECTION_MIGRATIONS, key=lambda item: item.version):
            if step.version > target_version:
                continue
            async with (
                self._pool.connection() as conn,
                conn.transaction(),
                conn.cursor(row_factory=tuple_row) as cursor,
            ):
                await self._ensure_ledger_and_lock(conn)
                await cursor.execute(
                    f"SELECT version FROM {self._LEDGER_TABLE} WHERE version = %s",
                    (step.version,),
                )
                if await cursor.fetchone() is not None:
                    continue
                for statement in step.up_sql:
                    await cursor.execute(statement)
                await cursor.execute(
                    f"INSERT INTO {self._LEDGER_TABLE} (version, name) VALUES (%s, %s)",
                    (step.version, step.name),
                )
        return await self.applied_versions()

    async def rollback(self, target: int = 0) -> list[int]:
        target_version = self._validate_int(target, "rollback target")
        steps = {step.version: step for step in PROJECTION_MIGRATIONS}
        if target_version != 0 and target_version not in steps:
            raise ValueError(
                f"unknown projection rollback target version {target_version!r}"
            )
        applied = set(await self.applied_versions())
        for step in sorted(
            PROJECTION_MIGRATIONS, key=lambda item: item.version, reverse=True
        ):
            if step.version <= target_version or step.version not in applied:
                continue
            async with (
                self._pool.connection() as conn,
                conn.transaction(),
                conn.cursor(row_factory=tuple_row) as cursor,
            ):
                await self._ensure_ledger_and_lock(conn)
                await cursor.execute(
                    f"SELECT version FROM {self._LEDGER_TABLE} WHERE version = %s",
                    (step.version,),
                )
                if await cursor.fetchone() is None:
                    continue
                for statement in step.down_sql:
                    await cursor.execute(statement)
                await cursor.execute(
                    f"DELETE FROM {self._LEDGER_TABLE} WHERE version = %s",
                    (step.version,),
                )
        return await self.applied_versions()

    @staticmethod
    def _validate_int(value: int, label: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"projection {label} must be a non-negative int, got {value!r}")
        return value
