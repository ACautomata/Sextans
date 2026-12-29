from django.db import migrations

FORWARD_SQL = """
CREATE TABLE IF NOT EXISTS session.raw_archive_search_entry (
    record_id uuid PRIMARY KEY,
    tenant_id uuid NOT NULL,
    user_id uuid NOT NULL,
    session_id uuid NOT NULL,
    actor_kind text NOT NULL,
    actor_id text NOT NULL,
    role text NOT NULL,
    kind text NOT NULL,
    sequence bigint NOT NULL,
    content_text text NOT NULL,
    tsv_bigram tsvector NOT NULL,
    sha256 text NOT NULL,
    byte_length bigint NOT NULL,
    created_at timestamptz NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS raw_archive_search_session_seq_idx
    ON session.raw_archive_search_entry (session_id, sequence);
CREATE INDEX IF NOT EXISTS raw_archive_search_bigram_gin
    ON session.raw_archive_search_entry USING gin (tsv_bigram);
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'raw_archive_search_kind_canonical'
          AND conrelid = 'session.raw_archive_search_entry'::regclass
    ) THEN
        ALTER TABLE session.raw_archive_search_entry
            ADD CONSTRAINT raw_archive_search_kind_canonical CHECK (kind <> 'model.request');
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'raw_archive_search_seq_positive'
          AND conrelid = 'session.raw_archive_search_entry'::regclass
    ) THEN
        ALTER TABLE session.raw_archive_search_entry
            ADD CONSTRAINT raw_archive_search_seq_positive CHECK (sequence >= 1);
    END IF;
END $$;
REVOKE ALL ON session.raw_archive_search_entry FROM PUBLIC;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agent_runtime') THEN
        GRANT USAGE ON SCHEMA session TO agent_runtime;
        GRANT SELECT, INSERT ON session.raw_archive_search_entry TO agent_runtime;
        REVOKE UPDATE, DELETE ON session.raw_archive_search_entry FROM agent_runtime;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'control_plane') THEN
        GRANT SELECT, INSERT ON session.raw_archive_search_entry TO control_plane;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_memory') THEN
        GRANT USAGE ON SCHEMA session TO mcp_memory;
        GRANT SELECT ON session.raw_archive_search_entry TO mcp_memory;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_memory_read') THEN
        REVOKE ALL ON session.raw_archive_search_entry FROM mcp_memory_read;
    END IF;
END $$;
"""

REVERSE_SQL = """
DROP TABLE IF EXISTS session.raw_archive_search_entry;
"""


class Migration(migrations.Migration):
    dependencies = [("session_db", "0030_authoritative_read_grants")]
    operations = [migrations.RunSQL(FORWARD_SQL, reverse_sql=REVERSE_SQL)]
