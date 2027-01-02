-- Re-runnable delivery grants. Apply after control-plane and all MCP migrations.
-- Owner-side migrations also grant these privileges so a fresh database started
-- only by docker compose is covered.
\connect sextans

-- Idempotent role provisioning for restored databases (skipped for non-createrole users).
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_roles
        WHERE rolname = current_user AND (rolsuper OR rolcreaterole)
    ) THEN
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_numerics') THEN
            CREATE ROLE mcp_numerics NOINHERIT LOGIN;
        END IF;
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_planning') THEN
            CREATE ROLE mcp_planning NOINHERIT LOGIN;
        END IF;
        ALTER ROLE mcp_numerics NOINHERIT;
        ALTER ROLE mcp_planning NOINHERIT;
    END IF;
END $$;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agent_runtime') THEN
        GRANT USAGE ON SCHEMA session TO agent_runtime;
        REVOKE DELETE, UPDATE, TRUNCATE, TRIGGER ON ALL TABLES IN SCHEMA session FROM agent_runtime;
        GRANT SELECT, INSERT ON session.raw_archive_record TO agent_runtime;
        REVOKE ALL ON SCHEMA identity FROM agent_runtime;
    END IF;
END $$;

-- Only object owners grant cross-schema access. Runtime cannot mutate raw facts.
SET ROLE control_plane;
-- Runtime authoritative-record lookups only read task-scoped rows.
GRANT SELECT ON session.tool_call, session.artifact, session.session TO agent_runtime;
ALTER FUNCTION session.complete_raw_archive_record(uuid) OWNER TO control_plane;
GRANT UPDATE ON session.raw_archive_record TO control_plane;
GRANT EXECUTE ON FUNCTION session.complete_raw_archive_record(uuid) TO agent_runtime;
GRANT SELECT, INSERT ON session.raw_archive_search_entry TO agent_runtime;
RESET ROLE;
