"""Persistent authoritative molecule validation and idempotent publication."""

from alembic import op

revision = "0001_publication"
down_revision = None
branch_labels = None
depends_on = None


class PublicationSchemaRevision:
    """Molecule properties publication table."""

    def upgrade(self) -> None:
        op.execute("CREATE SCHEMA IF NOT EXISTS mcp_properties")
        op.execute(
            """CREATE TABLE IF NOT EXISTS mcp_properties.publication (
                id uuid NOT NULL, tenant_id uuid NOT NULL, operation_id text NOT NULL,
                input jsonb NOT NULL, input_hash text NOT NULL, status text NOT NULL,
                report jsonb, artifact_card jsonb, created_at timestamptz NOT NULL,
                PRIMARY KEY (tenant_id, id),
                CONSTRAINT properties_publication_operation UNIQUE (tenant_id, operation_id)
            )"""
        )

    def downgrade(self) -> None:
        op.execute("DROP TABLE IF EXISTS mcp_properties.publication")


publication_schema_revision = PublicationSchemaRevision()
upgrade = publication_schema_revision.upgrade
downgrade = publication_schema_revision.downgrade
