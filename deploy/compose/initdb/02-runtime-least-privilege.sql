-- Re-runnable delivery grants. Apply after control-plane and all MCP migrations.
-- Owner-side migrations (control-plane 0029/0030, memory 0002/0003) also grant these
-- privileges so a fresh database started only by docker compose is covered.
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
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mcp_planning_read') THEN
            CREATE ROLE mcp_planning_read NOLOGIN;
        END IF;
        ALTER ROLE mcp_numerics NOINHERIT;
        ALTER ROLE mcp_planning NOINHERIT;
        GRANT mcp_planning_read TO mcp_planning;
    END IF;
END $$;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'agent_runtime') THEN
        GRANT USAGE ON SCHEMA session TO agent_runtime;
        REVOKE DELETE, UPDATE, TRUNCATE, TRIGGER ON ALL TABLES IN SCHEMA session FROM agent_runtime;
        GRANT SELECT, INSERT ON session.raw_archive_record TO agent_runtime;
        IF to_regclass('session.team_task') IS NOT NULL THEN
            GRANT SELECT ON session.team_task TO agent_runtime;
        END IF;
        REVOKE ALL ON SCHEMA identity, mcp_memory FROM agent_runtime;
    END IF;
END $$;

-- Only object owners grant cross-schema access. Runtime cannot mutate raw facts.
SET ROLE control_plane;
-- Memory authorizes every note/index write against authoritative task ownership.
GRANT USAGE ON SCHEMA identity, session TO mcp_memory;
GRANT SELECT ON identity.user, session.session TO mcp_memory;
-- Runtime authoritative-record lookups only read task-scoped rows.
GRANT SELECT ON session.tool_call, session.artifact, session.session TO agent_runtime;
ALTER FUNCTION session.complete_raw_archive_record(uuid) OWNER TO control_plane;
GRANT UPDATE ON session.raw_archive_record TO control_plane;
GRANT EXECUTE ON FUNCTION session.complete_raw_archive_record(uuid) TO agent_runtime;
GRANT SELECT ON session.raw_archive_record TO mcp_memory;
REVOKE ALL ON session.raw_archive_record FROM mcp_memory_read;
-- Experiment planning evidence reads: tool_call SELECT only, activated via SET LOCAL ROLE.
GRANT USAGE ON SCHEMA session TO mcp_planning_read;
GRANT SELECT ON session.tool_call TO mcp_planning_read;
GRANT SELECT, INSERT ON session.raw_archive_search_entry TO agent_runtime;
GRANT SELECT ON session.raw_archive_search_entry TO mcp_memory;
REVOKE ALL ON session.raw_archive_record, session.raw_archive_search_entry FROM mcp_memory_read;
RESET ROLE;

SET ROLE mcp_memory;
GRANT USAGE ON SCHEMA mcp_memory TO control_plane;
GRANT SELECT ON mcp_memory.hot_note_current TO control_plane;
GRANT SELECT ON mcp_memory.hot_note_revision TO control_plane;
GRANT SELECT ON mcp_memory.memory_index_revision TO control_plane;
GRANT USAGE ON SCHEMA mcp_memory TO agent_runtime;
REVOKE ALL ON mcp_memory.hot_note_current, mcp_memory.memory_index_revision FROM agent_runtime;
GRANT SELECT ON mcp_memory.hot_note_current, mcp_memory.memory_index_revision TO agent_runtime;
GRANT SELECT ON mcp_memory.raw_archive_canonical_scoped TO mcp_memory_read;
RESET ROLE;
