"""Create formulation and rule tables and indexes."""

from __future__ import annotations

from alembic import op

revision = "0001_formulation"
down_revision = None
branch_labels = None
depends_on = None


class FormulationSchemaRevision:
    """Formulation and rule schema tables and indexes."""

    def upgrade(self) -> None:
        op.execute(
            """
            CREATE TABLE IF NOT EXISTS formulation (
                id uuid PRIMARY KEY,
                tenant_id uuid NOT NULL,
                name text NOT NULL,
                components jsonb NOT NULL DEFAULT '[]'::jsonb,
                spec jsonb NOT NULL DEFAULT '{}'::jsonb,
                source text,
                created_at timestamptz NOT NULL
            )
            """
        )
        op.execute(
            "CREATE INDEX IF NOT EXISTS formulation_tenant_name_idx "
            "ON formulation (tenant_id, name)"
        )
        op.execute(
            """
            CREATE TABLE IF NOT EXISTS rule (
                id uuid PRIMARY KEY,
                tenant_id uuid NOT NULL,
                rule_key text NOT NULL,
                description text NOT NULL,
                expression jsonb NOT NULL,
                severity text NOT NULL CHECK (severity IN ('error', 'warning')),
                active boolean NOT NULL DEFAULT true,
                created_at timestamptz NOT NULL,
                CONSTRAINT rule_tenant_rule_key_key UNIQUE (tenant_id, rule_key)
            )
            """
        )
        op.execute(
            "CREATE INDEX IF NOT EXISTS rule_tenant_active_idx "
            "ON rule (tenant_id, active)"
        )

    def downgrade(self) -> None:
        op.execute("DROP TABLE IF EXISTS rule")
        op.execute("DROP TABLE IF EXISTS formulation")


formulation_schema_revision = FormulationSchemaRevision()
upgrade = formulation_schema_revision.upgrade
downgrade = formulation_schema_revision.downgrade
