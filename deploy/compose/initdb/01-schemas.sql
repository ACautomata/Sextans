-- Role credentials are injected from the environment (see docker-compose.yml / .env.example).
-- The psql \set lines keep the previous defaults when the variables are not provided.
\set control_plane_user control_plane
\getenv control_plane_user CONTROL_PLANE_DB_USER
\set control_plane_password control_plane
\getenv control_plane_password CONTROL_PLANE_DB_PASSWORD
\set agent_runtime_user agent_runtime
\getenv agent_runtime_user AGENT_RUNTIME_DB_USER
\set agent_runtime_password agent_runtime
\getenv agent_runtime_password AGENT_RUNTIME_DB_PASSWORD
\set mcp_compound_user mcp_compound
\getenv mcp_compound_user MCP_COMPOUND_DB_USER
\set mcp_compound_password mcp_compound
\getenv mcp_compound_password MCP_COMPOUND_DB_PASSWORD
\set mcp_knowledge_user mcp_knowledge
\getenv mcp_knowledge_user MCP_KNOWLEDGE_DB_USER
\set mcp_knowledge_password mcp_knowledge
\getenv mcp_knowledge_password MCP_KNOWLEDGE_DB_PASSWORD
\set mcp_formulation_user mcp_formulation
\getenv mcp_formulation_user MCP_FORMULATION_DB_USER
\set mcp_formulation_password mcp_formulation
\getenv mcp_formulation_password MCP_FORMULATION_DB_PASSWORD
\set mcp_templates_user mcp_templates
\getenv mcp_templates_user MCP_TEMPLATES_DB_USER
\set mcp_templates_password mcp_templates
\getenv mcp_templates_password MCP_TEMPLATES_DB_PASSWORD

CREATE ROLE :"control_plane_user" LOGIN PASSWORD :'control_plane_password';
CREATE ROLE :"agent_runtime_user" LOGIN PASSWORD :'agent_runtime_password';
\set mcp_properties_user mcp_properties
\getenv mcp_properties_user MCP_PROPERTIES_DB_USER
\set mcp_properties_password mcp_properties
\getenv mcp_properties_password MCP_PROPERTIES_DB_PASSWORD

CREATE ROLE :"mcp_compound_user" LOGIN PASSWORD :'mcp_compound_password';
CREATE ROLE :"mcp_properties_user" LOGIN PASSWORD :'mcp_properties_password';
CREATE ROLE :"mcp_knowledge_user" LOGIN PASSWORD :'mcp_knowledge_password';
CREATE ROLE :"mcp_formulation_user" LOGIN PASSWORD :'mcp_formulation_password';
CREATE ROLE :"mcp_templates_user" LOGIN PASSWORD :'mcp_templates_password';

\connect sextans

CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE SCHEMA identity AUTHORIZATION :"control_plane_user";
CREATE SCHEMA session AUTHORIZATION :"control_plane_user";
CREATE SCHEMA runtime_checkpoint AUTHORIZATION :"agent_runtime_user";
CREATE SCHEMA runtime_memory AUTHORIZATION :"agent_runtime_user";
CREATE SCHEMA mcp_compound AUTHORIZATION :"mcp_compound_user";
CREATE SCHEMA mcp_properties AUTHORIZATION :"mcp_properties_user";
CREATE SCHEMA mcp_knowledge AUTHORIZATION :"mcp_knowledge_user";
CREATE SCHEMA mcp_formulation AUTHORIZATION :"mcp_formulation_user";
CREATE SCHEMA mcp_templates AUTHORIZATION :"mcp_templates_user";

GRANT CONNECT ON DATABASE sextans TO :"control_plane_user", :"agent_runtime_user", :"mcp_compound_user", :"mcp_properties_user", :"mcp_knowledge_user", :"mcp_formulation_user", :"mcp_templates_user";
GRANT CREATE ON DATABASE sextans TO :"agent_runtime_user", :"mcp_compound_user", :"mcp_properties_user", :"mcp_knowledge_user", :"mcp_formulation_user", :"mcp_templates_user";
GRANT USAGE ON SCHEMA public TO :"control_plane_user", :"agent_runtime_user", :"mcp_compound_user", :"mcp_properties_user", :"mcp_knowledge_user", :"mcp_formulation_user", :"mcp_templates_user";

\set mcp_memory_user mcp_memory
\getenv mcp_memory_user MCP_MEMORY_DB_USER
\set mcp_memory_password mcp_memory
\getenv mcp_memory_password MCP_MEMORY_DB_PASSWORD
CREATE ROLE :"mcp_memory_user" LOGIN PASSWORD :'mcp_memory_password';
\set mcp_memory_read mcp_memory_read
\getenv mcp_memory_read MCP_MEMORY_READ_ROLE
CREATE ROLE :"mcp_memory_read" NOLOGIN;
-- The login may SET ROLE for scoped SQL; it inherits no write grants from the read role.
GRANT :"mcp_memory_read" TO :"mcp_memory_user";
ALTER ROLE :"mcp_memory_user" NOINHERIT;
CREATE SCHEMA mcp_memory AUTHORIZATION :"mcp_memory_user";
GRANT CONNECT ON DATABASE sextans TO :"mcp_memory_user";
GRANT CREATE ON DATABASE sextans TO :"mcp_memory_user";
-- Only authoritative identity/task reads cross the memory schema boundary.
GRANT USAGE ON SCHEMA identity, session TO :"mcp_memory_user";
-- Table grants are applied after migrations by 02-runtime-least-privilege.sql;
-- identity.user and session.session do not exist yet during initdb.
-- Control-plane receives a projection grant after the memory migration creates the table.
GRANT USAGE ON SCHEMA mcp_memory TO :"control_plane_user";

-- Numerical compute and experiment planning owner roles (NOINHERIT) plus scoped read group.
\set mcp_numerics_user mcp_numerics
\getenv mcp_numerics_user MCP_NUMERICS_DB_USER
\set mcp_numerics_password mcp_numerics
\getenv mcp_numerics_password MCP_NUMERICS_DB_PASSWORD
\set mcp_planning_user mcp_planning
\getenv mcp_planning_user MCP_PLANNING_DB_USER
\set mcp_planning_password mcp_planning
\getenv mcp_planning_password MCP_PLANNING_DB_PASSWORD
\set mcp_planning_read mcp_planning_read
\getenv mcp_planning_read MCP_PLANNING_READ_ROLE

SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', :'mcp_numerics_user', :'mcp_numerics_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'mcp_numerics_user') \gexec
SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', :'mcp_planning_user', :'mcp_planning_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'mcp_planning_user') \gexec
SELECT format('CREATE ROLE %I NOLOGIN', :'mcp_planning_read')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'mcp_planning_read') \gexec
ALTER ROLE :"mcp_numerics_user" NOINHERIT;
ALTER ROLE :"mcp_planning_user" NOINHERIT;
GRANT :"mcp_planning_read" TO :"mcp_planning_user";
CREATE SCHEMA IF NOT EXISTS mcp_numerics AUTHORIZATION :"mcp_numerics_user";
CREATE SCHEMA IF NOT EXISTS mcp_planning AUTHORIZATION :"mcp_planning_user";
GRANT CONNECT ON DATABASE sextans TO :"mcp_numerics_user", :"mcp_planning_user";
GRANT CREATE ON DATABASE sextans TO :"mcp_numerics_user", :"mcp_planning_user";
GRANT USAGE ON SCHEMA public TO :"mcp_numerics_user", :"mcp_planning_user";
GRANT USAGE ON SCHEMA session TO :"mcp_planning_read";
-- Table SELECT on session.tool_call is granted after migrations by 0031 and
-- 02-runtime-least-privilege.sql; mcp_numerics receives no session schema grants.
