"""Least-privilege scoped view for canonical archive read-only SQL."""

from __future__ import annotations

from alembic import op

revision = "0004_archive_canonical_sql"
down_revision = "0003_authoritative_read_grants"
branch_labels = None
depends_on = None

UPGRADE_SQL = """
CREATE OR REPLACE VIEW mcp_memory.raw_archive_canonical_scoped
WITH (security_barrier = true) AS
SELECT
    e.record_id,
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
  AND e.tenant_id = nullif(current_setting('sextans.tenant_id', true), '')::uuid
  AND e.session_id = nullif(current_setting('sextans.session_id', true), '')::uuid
  AND e.user_id = nullif(current_setting('sextans.user_id', true), '')::uuid
  AND current_setting('sextans.role', true) IN ('member', 'admin')
  AND (
      (
          current_setting('sextans.actor_kind', true) = 'main_assistant'
          AND current_setting('sextans.actor_id', true) = 'main'
          AND e.actor_kind IN ('main_assistant', 'teammate')
          AND e.actor_id <> ''
      )
      OR (
          current_setting('sextans.actor_kind', true) = 'teammate'
          AND e.actor_kind = 'teammate'
          AND e.actor_id = current_setting('sextans.actor_id', true)
          AND e.actor_id <> ''
      )
  );
REVOKE ALL ON mcp_memory.raw_archive_canonical_scoped FROM PUBLIC;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_memory') THEN
        GRANT USAGE ON SCHEMA mcp_memory TO mcp_memory;
        GRANT SELECT ON mcp_memory.raw_archive_canonical_scoped TO mcp_memory;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_memory_read') THEN
        GRANT USAGE ON SCHEMA mcp_memory TO mcp_memory_read;
        GRANT SELECT ON mcp_memory.raw_archive_canonical_scoped TO mcp_memory_read;
    END IF;
END $$;
"""

DOWNGRADE_SQL = """
DROP VIEW IF EXISTS mcp_memory.raw_archive_canonical_scoped;
"""


class ArchiveCanonicalSqlMigration:
    """Creates the scoped canonical archive view granted only to read roles."""

    def upgrade(self) -> None:
        op.execute(UPGRADE_SQL)

    def downgrade(self) -> None:
        op.execute(DOWNGRADE_SQL)


migration = ArchiveCanonicalSqlMigration()
upgrade = migration.upgrade
downgrade = migration.downgrade
