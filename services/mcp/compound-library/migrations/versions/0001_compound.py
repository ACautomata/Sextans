"""Create mcp_compound.compound table and indexes."""

from __future__ import annotations

from alembic import op

revision = "0001_compound"
down_revision = None
branch_labels = None
depends_on = None


class CompoundSchemaRevision:
    """Compound library schema tables and indexes."""

    def upgrade(self) -> None:
        op.execute(
            """
            CREATE TABLE IF NOT EXISTS mcp_compound.compound (
                id uuid PRIMARY KEY,
                tenant_id uuid NOT NULL,
                name text NOT NULL,
                cas_number text,
                smiles text,
                molecular_formula text,
                molecular_weight double precision,
                properties jsonb NOT NULL DEFAULT '{}'::jsonb,
                source text,
                created_at timestamptz NOT NULL
            )
            """
        )
        op.execute(
            "CREATE INDEX IF NOT EXISTS compound_tenant_cas_idx "
            "ON mcp_compound.compound (tenant_id, cas_number)"
        )
        op.execute(
            "CREATE INDEX IF NOT EXISTS compound_tenant_smiles_idx "
            "ON mcp_compound.compound (tenant_id, smiles)"
        )
        op.execute(
            "CREATE INDEX IF NOT EXISTS compound_tenant_name_idx "
            "ON mcp_compound.compound (tenant_id, name)"
        )

    def downgrade(self) -> None:
        op.execute("DROP TABLE IF EXISTS mcp_compound.compound")


compound_schema_revision = CompoundSchemaRevision()
upgrade = compound_schema_revision.upgrade
downgrade = compound_schema_revision.downgrade
