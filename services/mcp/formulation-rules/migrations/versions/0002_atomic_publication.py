"""Store complete domain validation and idempotent publication in one schema."""

from __future__ import annotations

from alembic import op

revision = "0002_atomic_publication"
down_revision = "0001_formulation"
branch_labels = None
depends_on = None


class AtomicPublicationSchemaRevision:
    """Atomic validation publication table and index."""

    def upgrade(self) -> None:
        op.execute(
            """
            CREATE TABLE IF NOT EXISTS mcp_formulation.publication (
                id uuid NOT NULL,
                tenant_id uuid NOT NULL,
                operation_id text NOT NULL,
                input jsonb NOT NULL,
                input_hash text NOT NULL,
                status text NOT NULL,
                rule_set_version text NOT NULL,
                implementation_version text NOT NULL,
                report jsonb,
                artifact_card jsonb,
                created_at timestamptz NOT NULL,
                PRIMARY KEY (tenant_id, id),
                CONSTRAINT publication_tenant_operation_key UNIQUE (tenant_id, operation_id),
                CONSTRAINT publication_status_valid CHECK (
                    status IN ('pending', 'passed', 'passed_with_warnings',
                               'failed', 'indeterminate')
                )
            )
            """
        )
        op.execute(
            "CREATE INDEX IF NOT EXISTS publication_tenant_validation_idx "
            "ON mcp_formulation.publication (tenant_id, id)"
        )

    def downgrade(self) -> None:
        op.execute("DROP TABLE IF EXISTS mcp_formulation.publication")


atomic_publication_schema_revision = AtomicPublicationSchemaRevision()
upgrade = atomic_publication_schema_revision.upgrade
downgrade = atomic_publication_schema_revision.downgrade
