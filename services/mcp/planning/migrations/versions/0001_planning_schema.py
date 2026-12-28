"""Baseline schema migration for experiment planning."""

from __future__ import annotations

from alembic import op

revision = "0001_planning_schema"
down_revision = None
branch_labels = None
depends_on = None


class PlanningSchemaMigration:
    """Ensures the isolated mcp_planning schema exists without touching other schemas."""

    def upgrade(self) -> None:
        op.execute("CREATE SCHEMA IF NOT EXISTS mcp_planning")

    def downgrade(self) -> None:
        # Business tables are owned by later revisions; keep shared schemas intact.
        return None


migration = PlanningSchemaMigration()
upgrade = migration.upgrade
downgrade = migration.downgrade
