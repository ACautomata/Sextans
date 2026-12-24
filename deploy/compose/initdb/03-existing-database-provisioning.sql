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
