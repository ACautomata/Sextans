"""Create the isolated hot-note projection and append-only memory event history."""

from __future__ import annotations

from alembic import op

revision = "0001_hot_note"
down_revision = None
branch_labels = None
depends_on = None


class HotNoteSchemaRevision:
    """Hot note history and append-only event tables."""

    def upgrade(self) -> None:
        op.execute(
            """
            CREATE TABLE IF NOT EXISTS mcp_memory.hot_note_revision (
                revision_id uuid PRIMARY KEY,
                tenant_id uuid NOT NULL,
                session_id uuid NOT NULL,
                version integer NOT NULL CHECK (version >= 1),
                content jsonb NOT NULL,
                content_sha256 text NOT NULL CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
                previous_sha256 text NULL CHECK (previous_sha256 ~ '^[0-9a-f]{64}$'),
                author_id uuid NOT NULL,
                created_at timestamptz NOT NULL,
                CONSTRAINT hot_note_scope_version_unique UNIQUE (tenant_id, session_id, version)
            )
            """
        )
        op.execute(
            """
            CREATE TABLE IF NOT EXISTS mcp_memory.hot_note_current (
                tenant_id uuid NOT NULL,
                session_id uuid NOT NULL,
                revision_id uuid NOT NULL REFERENCES mcp_memory.hot_note_revision(revision_id),
                version integer NOT NULL CHECK (version >= 1),
                content jsonb NOT NULL,
                content_sha256 text NOT NULL CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
                previous_sha256 text NULL,
                author_id uuid NOT NULL,
                created_at timestamptz NOT NULL,
                PRIMARY KEY (tenant_id, session_id)
            )
            """
        )
        op.execute(
            """
            CREATE TABLE IF NOT EXISTS mcp_memory.memory_event (
                event_id uuid PRIMARY KEY,
                tenant_id uuid NOT NULL,
                session_id uuid NOT NULL,
                event_type text NOT NULL CHECK (event_type = 'memory.hot_note.updated'),
                version integer NOT NULL CHECK (version >= 1),
                revision_id uuid NOT NULL REFERENCES mcp_memory.hot_note_revision(revision_id),
                actor_id uuid NOT NULL,
                data jsonb NOT NULL,
                created_at timestamptz NOT NULL,
                CONSTRAINT memory_event_revision_unique UNIQUE (revision_id)
            )
            """
        )
        op.execute(
            """
            CREATE OR REPLACE FUNCTION mcp_memory.append_hot_note_history_only()
            RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'hot note revisions and memory events are append-only';
            END
            $$
            """
        )
        for table in ("hot_note_revision", "memory_event"):
            op.execute(f"DROP TRIGGER IF EXISTS {table}_append_only ON mcp_memory.{table}")
            op.execute(
                f"CREATE TRIGGER {table}_append_only BEFORE UPDATE OR DELETE ON "
                f"mcp_memory.{table} FOR EACH ROW "
                "EXECUTE FUNCTION mcp_memory.append_hot_note_history_only()"
            )

    def downgrade(self) -> None:
        op.execute("DROP TABLE IF EXISTS mcp_memory.memory_event")
        op.execute("DROP TABLE IF EXISTS mcp_memory.hot_note_current")
        op.execute("DROP TABLE IF EXISTS mcp_memory.hot_note_revision")
        op.execute("DROP FUNCTION IF EXISTS mcp_memory.append_hot_note_history_only()")


hot_note_schema_revision = HotNoteSchemaRevision()
upgrade = hot_note_schema_revision.upgrade
downgrade = hot_note_schema_revision.downgrade
