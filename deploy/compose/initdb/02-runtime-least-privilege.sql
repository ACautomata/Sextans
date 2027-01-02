-- Re-runnable delivery grants. Apply after control-plane and all MCP migrations.
-- Owner-side migrations also grant these privileges so a fresh database started
-- only by docker compose is covered.
\connect sextans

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
-- Runtime task-access lookups only read session ownership; tool_call/artifact and
-- the session schema belongs to the control plane and has no runtime readers.
GRANT SELECT ON session.session TO agent_runtime;
ALTER FUNCTION session.complete_raw_archive_record(uuid) OWNER TO control_plane;
GRANT UPDATE ON session.raw_archive_record TO control_plane;
GRANT EXECUTE ON FUNCTION session.complete_raw_archive_record(uuid) TO agent_runtime;
GRANT SELECT, INSERT ON session.raw_archive_search_entry TO agent_runtime;
RESET ROLE;
