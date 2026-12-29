"""Create mcp_numerics.numerical_run persistent queue and audit table."""

from __future__ import annotations

from alembic import op

revision = "0002_numerical_run"
down_revision = "0001_numerics_schema"
branch_labels = None
depends_on = None


UPGRADE_SQL = """
CREATE TABLE IF NOT EXISTS mcp_numerics.numerical_run (
    id uuid PRIMARY KEY,
    result_kind text NOT NULL DEFAULT 'solver',
    operation_id text NOT NULL,
    tenant_id text NOT NULL,
    session_id text NOT NULL,
    user_id text NOT NULL,
    actor_kind text NOT NULL,
    actor_id text NOT NULL,
    tool_call_id text NOT NULL,
    code text NOT NULL,
    code_sha256 text NOT NULL CHECK (code_sha256 ~ '^[0-9a-f]{64}$'),
    params jsonb NOT NULL DEFAULT '{}'::jsonb,
    params_sha256 text NOT NULL CHECK (params_sha256 ~ '^[0-9a-f]{64}$'),
    request_hash text NOT NULL CHECK (request_hash ~ '^[0-9a-f]{64}$'),
    requested_resources jsonb NOT NULL DEFAULT '{}'::jsonb,
    resources jsonb NOT NULL DEFAULT '{}'::jsonb,
    walltime_seconds integer NOT NULL CHECK (walltime_seconds > 0),
    run_status text NOT NULL DEFAULT 'queued',
    detached boolean NOT NULL DEFAULT false,
    solver_backend text NOT NULL DEFAULT 'worker_pool',
    worker_id text NULL,
    lease_id text NULL,
    lease_expires_at timestamptz NULL,
    heartbeat_at timestamptz NULL,
    image_digest text NOT NULL DEFAULT '',
    environment_lock_hash text NOT NULL DEFAULT '',
    exit_code integer NULL,
    error_kind text NULL,
    error_message text NULL,
    result jsonb NULL,
    result_sha256 text NULL,
    result_truncated boolean NOT NULL DEFAULT false,
    metrics jsonb NULL,
    stdout text NOT NULL DEFAULT '',
    stdout_truncated boolean NOT NULL DEFAULT false,
    stdout_sha256 text NULL,
    stderr text NOT NULL DEFAULT '',
    stderr_truncated boolean NOT NULL DEFAULT false,
    stderr_sha256 text NULL,
    stdout_ref text NULL,
    stderr_ref text NULL,
    started_at timestamptz NULL,
    finished_at timestamptz NULL,
    duration_ms bigint NULL,
    completion_event_id uuid NULL,
    completion_delivered_at timestamptz NULL,
    delivery_attempts integer NOT NULL DEFAULT 0,
    next_delivery_at timestamptz NULL,
    last_delivery_error text NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT numerical_run_status_valid CHECK (
        run_status IN ('queued', 'running', 'succeeded', 'failed', 'timeout')
    ),
    CONSTRAINT result_kind_valid CHECK (result_kind = 'solver'),
    CONSTRAINT numerical_run_operation_unique UNIQUE (tenant_id, operation_id),
    CONSTRAINT numerical_run_completion_event_unique UNIQUE (completion_event_id)
);

CREATE INDEX IF NOT EXISTS numerical_run_tenant_session_created_idx
    ON mcp_numerics.numerical_run (tenant_id, session_id, created_at);
CREATE INDEX IF NOT EXISTS numerical_run_tenant_session_tool_call_idx
    ON mcp_numerics.numerical_run (tenant_id, session_id, tool_call_id);
CREATE INDEX IF NOT EXISTS numerical_run_pending_delivery_idx
    ON mcp_numerics.numerical_run (next_delivery_at, created_at)
    WHERE completion_delivered_at IS NULL AND completion_event_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS numerical_run_queue_idx
    ON mcp_numerics.numerical_run (created_at)
    WHERE run_status = 'queued';
CREATE INDEX IF NOT EXISTS numerical_run_lease_idx
    ON mcp_numerics.numerical_run (lease_expires_at)
    WHERE run_status = 'running';

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_numerics') THEN
        GRANT USAGE ON SCHEMA mcp_numerics TO mcp_numerics;
        GRANT SELECT, INSERT, UPDATE, DELETE ON mcp_numerics.numerical_run TO mcp_numerics;
    END IF;
END $$;
"""

DOWNGRADE_SQL = """
DROP INDEX IF EXISTS mcp_numerics.numerical_run_lease_idx;
DROP INDEX IF EXISTS mcp_numerics.numerical_run_queue_idx;
DROP INDEX IF EXISTS mcp_numerics.numerical_run_pending_delivery_idx;
DROP INDEX IF EXISTS mcp_numerics.numerical_run_tenant_session_tool_call_idx;
DROP INDEX IF EXISTS mcp_numerics.numerical_run_tenant_session_created_idx;
DROP TABLE IF EXISTS mcp_numerics.numerical_run;
"""


class NumericalRunTableMigration:
    """Alembic revision creating the five-status solver queue and delivery ledger."""

    def upgrade(self) -> None:
        op.execute(UPGRADE_SQL)

    def downgrade(self) -> None:
        op.execute(DOWNGRADE_SQL)


migration = NumericalRunTableMigration()
upgrade = migration.upgrade
downgrade = migration.downgrade
