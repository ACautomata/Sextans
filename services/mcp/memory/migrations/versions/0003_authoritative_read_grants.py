"""Least-privilege reads for the runtime authoritative-record lookup."""

from __future__ import annotations

from alembic import op

revision = "0003_authoritative_read_grants"
down_revision = "0002_memory_index"
branch_labels = None
depends_on = None

UPGRADE_SQL = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agent_runtime') THEN
        GRANT USAGE ON SCHEMA mcp_memory TO agent_runtime;
        REVOKE ALL ON mcp_memory.hot_note_current, mcp_memory.memory_index_revision
            FROM agent_runtime;
        GRANT SELECT ON mcp_memory.hot_note_current, mcp_memory.memory_index_revision
            TO agent_runtime;
    END IF;
END $$;
"""

DOWNGRADE_SQL = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agent_runtime') THEN
        REVOKE ALL ON mcp_memory.hot_note_current, mcp_memory.memory_index_revision
            FROM agent_runtime;
    END IF;
END $$;
"""


class AuthoritativeReadGrantMigration:
    """Grants runtime reads on the authoritative memory projections only."""

    def upgrade(self) -> None:
        op.execute(UPGRADE_SQL)

    def downgrade(self) -> None:
        op.execute(DOWNGRADE_SQL)


migration = AuthoritativeReadGrantMigration()
upgrade = migration.upgrade
downgrade = migration.downgrade
