"""Baseline schema ownership migration for numerical compute."""

from __future__ import annotations

from alembic import op

revision = "0001_numerics_schema"
down_revision = None
branch_labels = None
depends_on = None


class NumericsSchemaMigration:
    """Ensures the isolated mcp_numerics schema exists without touching other schemas."""

    def upgrade(self) -> None:
        op.execute("CREATE SCHEMA IF NOT EXISTS mcp_numerics")

    def downgrade(self) -> None:
        # Business tables are owned by later revisions; keep shared schemas intact.
        return None


migration = NumericsSchemaMigration()
upgrade = migration.upgrade
downgrade = migration.downgrade
