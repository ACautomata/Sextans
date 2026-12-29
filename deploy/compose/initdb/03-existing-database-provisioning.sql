-- Idempotent provisioning for restored and legacy databases.
-- Existing role passwords are deliberately preserved; no privileges are revoked.
\set mcp_properties_user mcp_properties
\getenv mcp_properties_user MCP_PROPERTIES_DB_USER
\set mcp_properties_password mcp_properties
\getenv mcp_properties_password MCP_PROPERTIES_DB_PASSWORD

SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', :'mcp_properties_user', :'mcp_properties_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'mcp_properties_user') \gexec
GRANT CONNECT, CREATE ON DATABASE sextans TO :"mcp_properties_user";
CREATE SCHEMA IF NOT EXISTS mcp_properties AUTHORIZATION :"mcp_properties_user";
GRANT USAGE ON SCHEMA public TO :"mcp_properties_user";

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
GRANT CONNECT, CREATE ON DATABASE sextans TO :"mcp_numerics_user", :"mcp_planning_user";
GRANT USAGE ON SCHEMA public TO :"mcp_numerics_user", :"mcp_planning_user";
SELECT format('GRANT USAGE ON SCHEMA session TO %I', :'mcp_planning_read')
WHERE to_regnamespace('session') IS NOT NULL \gexec
