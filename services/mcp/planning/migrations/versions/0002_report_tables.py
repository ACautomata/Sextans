"""Append-only submission audit and authoritative publication tables for planning."""

from __future__ import annotations

from alembic import op

revision = "0002_report_tables"
down_revision = "0001_planning_schema"
branch_labels = None
depends_on = None


class ReportTablesMigration:
    """Creates mcp_planning audit/publication tables without session FK cascades."""

    def upgrade(self) -> None:
        op.execute("CREATE SCHEMA IF NOT EXISTS mcp_planning")
        op.execute(
            """
            CREATE TABLE IF NOT EXISTS mcp_planning.report_submission (
                id uuid PRIMARY KEY,
                tenant_id uuid NOT NULL,
                session_id uuid NOT NULL,
                user_id text NOT NULL,
                tool_call_id text NULL,
                operation_id text NULL,
                submission_kind text NOT NULL,
                report_id uuid NULL,
                payload jsonb NOT NULL,
                input_hash text NOT NULL,
                validation jsonb NOT NULL,
                validation_status text NOT NULL,
                passed boolean NOT NULL,
                rule_set_version text NOT NULL,
                implementation_version text NOT NULL,
                evidence_snapshot jsonb NOT NULL,
                evidence_hash text NOT NULL,
                reason text NOT NULL,
                created_at timestamptz NOT NULL DEFAULT now(),
                CONSTRAINT report_submission_kind_check CHECK (
                    submission_kind IN ('submit', 'validate_only')
                ),
                CONSTRAINT report_submission_status_check CHECK (
                    validation_status IN (
                        'passed', 'passed_with_warnings', 'failed', 'indeterminate'
                    )
                )
            )
            """
        )
        op.execute(
            """
            CREATE INDEX IF NOT EXISTS report_submission_tenant_session_idx
            ON mcp_planning.report_submission (tenant_id, session_id, created_at)
            """
        )
        op.execute(
            """
            CREATE INDEX IF NOT EXISTS report_submission_tenant_input_hash_idx
            ON mcp_planning.report_submission (tenant_id, input_hash)
            """
        )
        op.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS report_submission_tenant_operation_unique
            ON mcp_planning.report_submission (tenant_id, operation_id)
            WHERE operation_id IS NOT NULL
            """
        )
        op.execute(
            """
            CREATE TABLE IF NOT EXISTS mcp_planning.report_publication (
                artifact_id uuid PRIMARY KEY,
                report_id uuid NOT NULL,
                submission_id uuid NOT NULL,
                tenant_id uuid NOT NULL,
                session_id uuid NOT NULL,
                user_id text NOT NULL,
                title text NOT NULL,
                goal text NOT NULL,
                card jsonb NOT NULL,
                payload jsonb NOT NULL,
                validation_id text NOT NULL,
                validation jsonb NOT NULL,
                rule_set_version text NOT NULL,
                implementation_version text NOT NULL,
                created_at timestamptz NOT NULL DEFAULT now(),
                CONSTRAINT report_publication_tenant_validation_unique
                    UNIQUE (tenant_id, validation_id),
                CONSTRAINT report_publication_tenant_report_unique
                    UNIQUE (tenant_id, report_id)
            )
            """
        )
        op.execute(
            """
            CREATE INDEX IF NOT EXISTS report_publication_tenant_created_idx
            ON mcp_planning.report_publication (tenant_id, created_at DESC)
            """
        )
        op.execute(
            """
            CREATE INDEX IF NOT EXISTS report_publication_submission_idx
            ON mcp_planning.report_publication (submission_id)
            """
        )
        op.execute(
            """
            CREATE OR REPLACE FUNCTION mcp_planning.prevent_report_mutation()
            RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'mcp_planning report records are append-only';
            END
            $$
            """
        )
        for table in ("report_submission", "report_publication"):
            op.execute(f"DROP TRIGGER IF EXISTS {table}_append_only ON mcp_planning.{table}")
            op.execute(
                f"CREATE TRIGGER {table}_append_only "
                f"BEFORE UPDATE OR DELETE ON mcp_planning.{table} "
                "FOR EACH ROW EXECUTE FUNCTION mcp_planning.prevent_report_mutation()"
            )

    def downgrade(self) -> None:
        for table in ("report_publication", "report_submission"):
            op.execute(f"DROP TRIGGER IF EXISTS {table}_append_only ON mcp_planning.{table}")
        op.execute("DROP TABLE IF EXISTS mcp_planning.report_publication")
        op.execute("DROP TABLE IF EXISTS mcp_planning.report_submission")
        op.execute("DROP FUNCTION IF EXISTS mcp_planning.prevent_report_mutation()")


migration = ReportTablesMigration()
upgrade = migration.upgrade
downgrade = migration.downgrade
