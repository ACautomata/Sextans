"""Deliberate semantic bookmarks and a session-scoped read-only SQL view."""

from __future__ import annotations

from alembic import op

revision = "0002_memory_index"
down_revision = "0001_hot_note"
branch_labels = None
depends_on = None


class MemoryIndexMigration:
    """Revision storage and server-enforced projection; raw payloads stay in #116."""

    def upgrade(self) -> None:
        for statement in (
            "ALTER TABLE mcp_memory.memory_event "
            "DROP CONSTRAINT IF EXISTS memory_event_revision_unique",
            "ALTER TABLE mcp_memory.memory_event "
            "DROP CONSTRAINT IF EXISTS memory_event_revision_id_fkey",
            "ALTER TABLE mcp_memory.memory_event "
            "DROP CONSTRAINT IF EXISTS memory_event_event_type_check",
            "ALTER TABLE mcp_memory.memory_event ALTER COLUMN revision_id DROP NOT NULL",
            "ALTER TABLE mcp_memory.memory_event ADD COLUMN IF NOT EXISTS index_id uuid NULL",
        ):
            op.execute(statement)
        op.execute(
            """ALTER TABLE mcp_memory.memory_event ADD CONSTRAINT memory_event_type_valid
            CHECK (event_type IN ('memory.hot_note.updated', 'memory.index.created',
            'memory.index.revised'))"""
        )
        op.execute(
            """
            CREATE TABLE mcp_memory.memory_index_revision (
                index_id uuid NOT NULL,
                tenant_id uuid NOT NULL,
                session_id uuid NOT NULL,
                version integer NOT NULL CHECK (version >= 1),
                idempotency_key text NOT NULL,
                reason text NOT NULL,
                summary text NOT NULL,
                tags jsonb NOT NULL,
                record_refs jsonb NOT NULL,
                content_sha256 text NOT NULL CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
                user_id uuid NOT NULL,
                actor_id text NOT NULL,
                actor_kind text NOT NULL CHECK (actor_kind IN ('main_assistant', 'teammate')),
                actor_role text NOT NULL,
                created_at timestamptz NOT NULL,
                PRIMARY KEY (index_id, version),
                UNIQUE (tenant_id, session_id, idempotency_key)
            )
            """
        )
        op.execute(
            """CREATE INDEX memory_index_scope_order ON mcp_memory.memory_index_revision
            (tenant_id, session_id, index_id, version DESC)"""
        )
        op.execute(
            """CREATE INDEX memory_index_reference_lookup ON mcp_memory.memory_index_revision
            USING gin (record_refs jsonb_path_ops)"""
        )
        op.execute(
            """ALTER TABLE mcp_memory.memory_event ADD CONSTRAINT memory_event_index_fk
            FOREIGN KEY (index_id, version)
            REFERENCES mcp_memory.memory_index_revision(index_id, version)"""
        )
        op.execute(
            """CREATE UNIQUE INDEX memory_index_event_version_unique
            ON mcp_memory.memory_event (index_id, version) WHERE index_id IS NOT NULL"""
        )
        op.execute(
            """
            CREATE VIEW mcp_memory.memory_index_scoped
            WITH (security_barrier = true) AS
            SELECT index_id, version, reason, summary, tags, record_refs, content_sha256,
                   actor_id, created_at, 'agent_summary'::text AS provenance,
                   (reference.value ->> 'record_id')::uuid AS record_id
            FROM mcp_memory.memory_index_revision
            CROSS JOIN LATERAL jsonb_array_elements(memory_index_revision.record_refs)
                reference(value)
            WHERE tenant_id = nullif(current_setting('sextans.tenant_id', true), '')::uuid
              AND session_id = nullif(current_setting('sextans.session_id', true), '')::uuid
              AND (current_setting('sextans.role', true) = 'admin'
                   OR actor_id = current_setting('sextans.actor_id', true))
              AND (index_id, version) IN (
                  SELECT candidate.index_id, max(candidate.version)
                  FROM mcp_memory.memory_index_revision candidate
                  WHERE candidate.tenant_id = memory_index_revision.tenant_id
                    AND candidate.session_id = memory_index_revision.session_id
                  GROUP BY candidate.index_id
              )
            """
        )
        op.execute("REVOKE ALL ON mcp_memory.memory_index_scoped FROM PUBLIC")
        op.execute(
            """
            CREATE FUNCTION mcp_memory.reject_memory_index_mutation()
            RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'memory index revisions are append-only'
                USING ERRCODE = 'insufficient_privilege'; END
            $$
            """
        )
        op.execute(
            """CREATE TRIGGER memory_index_revision_append_only
            BEFORE UPDATE OR DELETE ON mcp_memory.memory_index_revision
            FOR EACH ROW EXECUTE FUNCTION mcp_memory.reject_memory_index_mutation()"""
        )
        op.execute(
            """
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_memory') THEN
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_memory_read') THEN
                        RAISE EXCEPTION 'mcp_memory_read must be provisioned by initdb';
                    END IF;
                    GRANT SELECT, INSERT
                        ON mcp_memory.memory_index_revision TO mcp_memory;
                    ALTER TABLE mcp_memory.memory_index_revision OWNER TO mcp_memory;
                    GRANT SELECT ON mcp_memory.memory_index_scoped TO mcp_memory;
                    -- Raw archive owner grants this read in control-plane migration 0029.
                END IF;
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_memory_read') THEN
                    GRANT USAGE ON SCHEMA mcp_memory TO mcp_memory_read;
                    GRANT SELECT ON mcp_memory.memory_index_scoped TO mcp_memory_read;
                    REVOKE ALL ON mcp_memory.memory_index_revision FROM mcp_memory_read;
                    -- Raw archive owner revokes this read in control-plane migration 0029.
                END IF;
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'control_plane') THEN
                    GRANT USAGE ON SCHEMA mcp_memory TO control_plane;
                    GRANT SELECT ON mcp_memory.hot_note_current TO control_plane;
                    GRANT SELECT ON mcp_memory.hot_note_revision TO control_plane;
                    GRANT SELECT ON mcp_memory.memory_index_revision TO control_plane;
                END IF;
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agent_runtime') THEN
                    REVOKE ALL ON SCHEMA mcp_memory FROM agent_runtime;
                END IF;
            END $$
            """
        )

    def downgrade(self) -> None:
        op.execute("DROP VIEW IF EXISTS mcp_memory.memory_index_scoped")
        op.execute("DROP TABLE IF EXISTS mcp_memory.memory_index_revision")


migration = MemoryIndexMigration()
upgrade = migration.upgrade
downgrade = migration.downgrade
