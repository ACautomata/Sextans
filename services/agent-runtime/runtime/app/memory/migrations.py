from __future__ import annotations

from dataclasses import dataclass

from psycopg import AsyncConnection
from psycopg.rows import tuple_row
from psycopg_pool import AsyncConnectionPool


@dataclass(frozen=True)
class MemoryMigrationStep:
    """One reversible, versioned schema migration for runtime_memory."""

    version: int
    name: str
    up_sql: tuple[str, ...]
    down_sql: tuple[str, ...]


_MEMORY_CARD_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS runtime_memory.memory_card (
    card_id UUID PRIMARY KEY,
    tenant_id UUID NOT NULL,
    session_id UUID NOT NULL,
    card_key TEXT NOT NULL,
    version INTEGER NOT NULL,
    kind TEXT NOT NULL,
    value TEXT NOT NULL,
    value_tsv TSVECTOR NOT NULL,
    refs JSONB NOT NULL,
    tags JSONB NOT NULL DEFAULT '[]'::jsonb,
    pinned BOOLEAN NOT NULL DEFAULT FALSE,
    state TEXT NOT NULL,
    superseded_by UUID NULL REFERENCES runtime_memory.memory_card(card_id)
        DEFERRABLE INITIALLY DEFERRED,
    valid_to TIMESTAMPTZ NULL,
    idempotency_key TEXT NULL,
    author_user_id UUID NOT NULL,
    actor_kind TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    actor_role TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    CONSTRAINT memory_card_key_format CHECK (
        char_length(card_key) BETWEEN 1 AND 200 AND card_key !~ '\\s'
    ),
    CONSTRAINT memory_card_version_positive CHECK (version >= 1),
    CONSTRAINT memory_card_kind_valid CHECK (kind IN (
        'goal', 'hotspot', 'hypothesis', 'question',
        'retrieval_manual', 'sql_template', 'note', 'bookmark'
    )),
    CONSTRAINT memory_card_state_valid CHECK (state IN ('active', 'superseded', 'tombstoned')),
    CONSTRAINT memory_card_refs_array CHECK (
        jsonb_typeof(refs) = 'array' AND jsonb_array_length(refs) >= 1
    ),
    CONSTRAINT memory_card_tags_array CHECK (jsonb_typeof(tags) = 'array'),
    CONSTRAINT memory_card_sha256_format CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
    CONSTRAINT memory_card_state_consistent CHECK (
        (state <> 'superseded' OR (superseded_by IS NOT NULL AND valid_to IS NOT NULL))
        AND (state <> 'active' OR (superseded_by IS NULL AND valid_to IS NULL))
        AND (state <> 'tombstoned' OR (
            superseded_by IS NULL AND value = '' AND pinned = FALSE
        ))
    ),
    CONSTRAINT memory_card_key_version_unique UNIQUE (tenant_id, session_id, card_key, version)
)
"""

_MEMORY_CARD_GUARD_SQL = """
CREATE OR REPLACE FUNCTION runtime_memory.memory_card_guard() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'memory_card is append-only; use memory_forget to tombstone'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF TG_OP = 'UPDATE' THEN
        IF OLD.state <> 'active' OR NEW.state <> 'superseded' THEN
            RAISE EXCEPTION 'memory_card only allows active -> superseded updates'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        IF NEW.card_id IS DISTINCT FROM OLD.card_id
           OR NEW.tenant_id IS DISTINCT FROM OLD.tenant_id
           OR NEW.session_id IS DISTINCT FROM OLD.session_id
           OR NEW.card_key IS DISTINCT FROM OLD.card_key
           OR NEW.version IS DISTINCT FROM OLD.version
           OR NEW.kind IS DISTINCT FROM OLD.kind
           OR NEW.value IS DISTINCT FROM OLD.value
           OR NEW.value_tsv IS DISTINCT FROM OLD.value_tsv
           OR NEW.refs IS DISTINCT FROM OLD.refs
           OR NEW.tags IS DISTINCT FROM OLD.tags
           OR NEW.pinned IS DISTINCT FROM OLD.pinned
           OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
           OR NEW.author_user_id IS DISTINCT FROM OLD.author_user_id
           OR NEW.actor_kind IS DISTINCT FROM OLD.actor_kind
           OR NEW.actor_id IS DISTINCT FROM OLD.actor_id
           OR NEW.actor_role IS DISTINCT FROM OLD.actor_role
           OR NEW.content_sha256 IS DISTINCT FROM OLD.content_sha256
           OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
            RAISE EXCEPTION 'memory_card immutable fields cannot change'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.state = 'superseded' THEN
        RAISE EXCEPTION 'new memory_card rows must be active or tombstoned'
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.version <> COALESCE((
        SELECT MAX(version) FROM runtime_memory.memory_card
        WHERE tenant_id = NEW.tenant_id
          AND session_id = NEW.session_id
          AND card_key = NEW.card_key
    ), 0) + 1 THEN
        RAISE EXCEPTION 'memory_card version must be the next version for its key'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql
"""

_MEMORY_CARD_EVENT_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS runtime_memory.memory_card_event (
    event_id UUID PRIMARY KEY,
    tenant_id UUID NOT NULL,
    session_id UUID NOT NULL,
    card_id UUID NOT NULL,
    card_key TEXT NOT NULL,
    version INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    actor_kind TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    author_user_id UUID NOT NULL,
    data JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    CONSTRAINT memory_card_event_type_valid CHECK (
        event_type IN ('memory.card.written', 'memory.card.tombstoned')
    ),
    CONSTRAINT memory_card_event_sha256_format CHECK (content_sha256 ~ '^[0-9a-f]{64}$')
)
"""

_MEMORY_CARD_EVENT_GUARD_SQL = """
CREATE OR REPLACE FUNCTION runtime_memory.memory_card_event_append_only() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'memory_card_event is append-only'
        USING ERRCODE = 'insufficient_privilege';
END;
$$ LANGUAGE plpgsql
"""

_CANONICAL_ARCHIVE_VIEW_SQL = """
CREATE OR REPLACE VIEW runtime_memory.canonical_archive
WITH (security_invoker = true) AS
SELECT
    e.record_id,
    e.tenant_id,
    e.user_id,
    e.session_id,
    e.sequence,
    e.kind,
    r.run_id,
    e.actor_kind,
    e.actor_id,
    e.role,
    e.sha256,
    e.byte_length,
    e.content_text,
    e.created_at,
    'raw_fact'::text AS provenance
FROM session.raw_archive_search_entry e
JOIN session.raw_archive_record r ON r.id = e.record_id
WHERE r.tenant_id = e.tenant_id
  AND r.session_id = e.session_id
  AND r.user_id = e.user_id
  AND r.complete = TRUE
  AND r.completed_at IS NOT NULL
  AND e.kind <> 'model.request'
  AND r.kind <> 'model.request'
"""

_MEMORY_CARD_ACTIVE_VIEW_SQL = """
CREATE OR REPLACE VIEW runtime_memory.memory_card_active
WITH (security_invoker = true) AS
SELECT
    card_id,
    tenant_id,
    session_id,
    card_key AS "key",
    version,
    kind,
    value,
    refs,
    tags,
    pinned,
    actor_kind,
    actor_id,
    content_sha256,
    created_at,
    'agent_summary'::text AS provenance
FROM runtime_memory.memory_card
WHERE state = 'active'
"""

_MEMORY_CARD_HISTORY_VIEW_SQL = """
CREATE OR REPLACE VIEW runtime_memory.memory_card_history
WITH (security_invoker = true) AS
SELECT
    c.card_id,
    c.tenant_id,
    c.session_id,
    c.card_key AS "key",
    c.version,
    c.kind,
    CASE
        WHEN c.state = 'tombstoned' OR EXISTS (
            SELECT 1 FROM runtime_memory.memory_card t
            WHERE t.tenant_id = c.tenant_id
              AND t.session_id = c.session_id
              AND t.card_key = c.card_key
              AND t.state = 'tombstoned'
              AND t.version > c.version
        )
        THEN NULL
        ELSE c.value
    END AS value,
    c.refs,
    c.tags,
    c.pinned,
    c.state,
    c.superseded_by,
    c.valid_to,
    c.idempotency_key,
    c.actor_kind,
    c.actor_id,
    c.content_sha256,
    c.created_at,
    'agent_summary'::text AS provenance
FROM runtime_memory.memory_card c
"""

MEMORY_MIGRATIONS: tuple[MemoryMigrationStep, ...] = (
    MemoryMigrationStep(
        version=1,
        name="create_runtime_memory_card_core",
        up_sql=(
            "CREATE SCHEMA IF NOT EXISTS runtime_memory",
            _MEMORY_CARD_TABLE_SQL,
            "CREATE UNIQUE INDEX IF NOT EXISTS memory_card_active_key_idx "
            "ON runtime_memory.memory_card (tenant_id, session_id, card_key) "
            "WHERE state = 'active'",
            "CREATE UNIQUE INDEX IF NOT EXISTS memory_card_idempotency_idx "
            "ON runtime_memory.memory_card (tenant_id, session_id, idempotency_key) "
            "WHERE idempotency_key IS NOT NULL",
            "CREATE INDEX IF NOT EXISTS memory_card_value_tsv_gin "
            "ON runtime_memory.memory_card USING gin (value_tsv)",
            "CREATE INDEX IF NOT EXISTS memory_card_session_idx "
            "ON runtime_memory.memory_card (tenant_id, session_id, state, card_key)",
            _MEMORY_CARD_GUARD_SQL,
            "DROP TRIGGER IF EXISTS memory_card_guard_trigger ON runtime_memory.memory_card",
            "CREATE TRIGGER memory_card_guard_trigger "
            "BEFORE INSERT OR UPDATE OR DELETE ON runtime_memory.memory_card "
            "FOR EACH ROW EXECUTE FUNCTION runtime_memory.memory_card_guard()",
            _MEMORY_CARD_EVENT_TABLE_SQL,
            "CREATE INDEX IF NOT EXISTS memory_card_event_session_idx "
            "ON runtime_memory.memory_card_event (tenant_id, session_id, created_at)",
            _MEMORY_CARD_EVENT_GUARD_SQL,
            "DROP TRIGGER IF EXISTS memory_card_event_guard_trigger "
            "ON runtime_memory.memory_card_event",
            "CREATE TRIGGER memory_card_event_guard_trigger "
            "BEFORE UPDATE OR DELETE ON runtime_memory.memory_card_event "
            "FOR EACH ROW EXECUTE FUNCTION runtime_memory.memory_card_event_append_only()",
            _CANONICAL_ARCHIVE_VIEW_SQL,
            _MEMORY_CARD_ACTIVE_VIEW_SQL,
            _MEMORY_CARD_HISTORY_VIEW_SQL,
        ),
        down_sql=(
            "DROP VIEW IF EXISTS runtime_memory.memory_card_history",
            "DROP VIEW IF EXISTS runtime_memory.memory_card_active",
            "DROP VIEW IF EXISTS runtime_memory.canonical_archive",
            "DROP TRIGGER IF EXISTS memory_card_event_guard_trigger "
            "ON runtime_memory.memory_card_event",
            "DROP TRIGGER IF EXISTS memory_card_guard_trigger ON runtime_memory.memory_card",
            "DROP FUNCTION IF EXISTS runtime_memory.memory_card_event_append_only()",
            "DROP FUNCTION IF EXISTS runtime_memory.memory_card_guard()",
            "DROP TABLE IF EXISTS runtime_memory.memory_card_event",
            "DROP TABLE IF EXISTS runtime_memory.memory_card",
        ),
    ),
)


class PostgresMemoryMigrator:
    """Applies and rolls back ledger-tracked runtime_memory migrations."""

    _LEDGER_TABLE = "runtime_memory.memory_card_migration"
    _LOCK_KEY = "runtime_memory_migrations"
    _LEDGER_DDL = (
        "CREATE TABLE IF NOT EXISTS runtime_memory.memory_card_migration ("
        "version INTEGER PRIMARY KEY, "
        "name TEXT NOT NULL, "
        "applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"
    )

    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool

    @staticmethod
    def known_versions() -> tuple[int, ...]:
        return tuple(step.version for step in MEMORY_MIGRATIONS)

    async def _ensure_ledger_and_lock(self, conn: AsyncConnection) -> None:
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))", (self._LOCK_KEY,)
        )
        await conn.execute("CREATE SCHEMA IF NOT EXISTS runtime_memory")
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
        steps = {step.version: step for step in MEMORY_MIGRATIONS}
        if target is None:
            target_version = max(steps)
        else:
            target_version = self._validate_int(target, "target")
            if target_version not in steps:
                raise ValueError(
                    f"unknown memory migration target version {target_version!r}"
                )
        for step in sorted(MEMORY_MIGRATIONS, key=lambda item: item.version):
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
        steps = {step.version: step for step in MEMORY_MIGRATIONS}
        if target_version != 0 and target_version not in steps:
            raise ValueError(
                f"unknown memory rollback target version {target_version!r}"
            )
        applied = set(await self.applied_versions())
        for step in sorted(
            MEMORY_MIGRATIONS, key=lambda item: item.version, reverse=True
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
            raise ValueError(f"memory {label} must be a non-negative int, got {value!r}")
        return value
