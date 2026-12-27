-- Re-runnable delivery grants. Apply after control-plane and all MCP migrations.
-- Owner-side migrations (control-plane 0029, memory 0003) also grant these
-- privileges so a fresh database started only by docker compose is covered.
\connect sextans
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agent_runtime') THEN
        GRANT USAGE ON SCHEMA session TO agent_runtime;
        REVOKE DELETE, UPDATE, TRUNCATE, TRIGGER ON ALL TABLES IN SCHEMA session FROM agent_runtime;
        GRANT SELECT, INSERT ON session.raw_archive_record TO agent_runtime;
        REVOKE ALL ON SCHEMA identity, mcp_memory FROM agent_runtime;
    END IF;
END $$;

-- Only object owners grant cross-schema access. Runtime cannot mutate raw facts.
SET ROLE control_plane;
-- Memory authorizes every note/index write against authoritative task ownership.
GRANT USAGE ON SCHEMA identity, session TO mcp_memory;
GRANT SELECT ON identity.user, session.session TO mcp_memory;
ALTER FUNCTION session.complete_raw_archive_record(uuid) OWNER TO control_plane;
GRANT UPDATE ON session.raw_archive_record TO control_plane;
GRANT EXECUTE ON FUNCTION session.complete_raw_archive_record(uuid) TO agent_runtime;
GRANT SELECT ON session.raw_archive_record TO mcp_memory;
REVOKE ALL ON session.raw_archive_record FROM mcp_memory_read;
RESET ROLE;

SET ROLE mcp_memory;
GRANT USAGE ON SCHEMA mcp_memory TO control_plane;
GRANT SELECT ON mcp_memory.hot_note_current TO control_plane;
GRANT SELECT ON mcp_memory.hot_note_revision TO control_plane;
GRANT SELECT ON mcp_memory.memory_index_revision TO control_plane;
RESET ROLE;
