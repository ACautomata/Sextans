"""Create mcp_templates.template table and indexes."""

from __future__ import annotations

from alembic import op

revision = "0001_template"
down_revision = None
branch_labels = None
depends_on = None


class TemplateSchemaRevision:
    """Template schema table and index."""

    def upgrade(self) -> None:
        op.execute(
            """
            CREATE TABLE IF NOT EXISTS mcp_templates.template (
                id uuid PRIMARY KEY,
                tenant_id uuid NOT NULL,
                name text NOT NULL,
                description text NOT NULL DEFAULT '',
                body jsonb NOT NULL,
                version integer NOT NULL CHECK (version >= 1),
                active boolean NOT NULL DEFAULT true,
                created_at timestamptz NOT NULL,
                CONSTRAINT template_tenant_name_version_key UNIQUE (tenant_id, name, version)
            )
            """
        )
        op.execute(
            "CREATE INDEX IF NOT EXISTS template_tenant_name_active_idx "
            "ON mcp_templates.template (tenant_id, name, active)"
        )

    def downgrade(self) -> None:
        op.execute("DROP TABLE IF EXISTS mcp_templates.template")


template_schema_revision = TemplateSchemaRevision()
upgrade = template_schema_revision.upgrade
downgrade = template_schema_revision.downgrade
