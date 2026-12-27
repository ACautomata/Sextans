"""Owner-side cross-schema grants for mcp_memory deployments."""

from __future__ import annotations

from alembic import op

revision = "0003_memory_cross_schema_grants"
down_revision = "0002_memory_index"
branch_labels = None
depends_on = None

CROSS_SCHEMA_GRANTS_SQL = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'control_plane') THEN
        GRANT USAGE ON SCHEMA mcp_memory TO control_plane;
        GRANT SELECT ON mcp_memory.hot_note_current TO control_plane;
        GRANT SELECT ON mcp_memory.hot_note_revision TO control_plane;
        GRANT SELECT ON mcp_memory.memory_index_revision TO control_plane;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agent_runtime') THEN
        REVOKE ALL ON SCHEMA mcp_memory FROM agent_runtime;
    END IF;
END $$;
"""


class MemoryCrossSchemaGrants:
    def upgrade(self) -> None:
        op.execute(CROSS_SCHEMA_GRANTS_SQL)

    def downgrade(self) -> None:
        pass


migration = MemoryCrossSchemaGrants()
upgrade = migration.upgrade
downgrade = migration.downgrade
