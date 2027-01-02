-- Idempotent per-MCP database provisioning: every database-owning MCP service
-- owns one database and one login role on this PostgreSQL instance.
\set control_plane_user control_plane
\getenv control_plane_user CONTROL_PLANE_DB_USER
\set agent_runtime_user agent_runtime
\getenv agent_runtime_user AGENT_RUNTIME_DB_USER
\set mcp_compound_user mcp_compound
\getenv mcp_compound_user MCP_COMPOUND_DB_USER
\set mcp_compound_password mcp_compound
\getenv mcp_compound_password MCP_COMPOUND_DB_PASSWORD
\set mcp_properties_user mcp_properties
\getenv mcp_properties_user MCP_PROPERTIES_DB_USER
\set mcp_properties_password mcp_properties
\getenv mcp_properties_password MCP_PROPERTIES_DB_PASSWORD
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
\set mcp_numerics_user mcp_numerics
\getenv mcp_numerics_user MCP_NUMERICS_DB_USER
\set mcp_numerics_password mcp_numerics
\getenv mcp_numerics_password MCP_NUMERICS_DB_PASSWORD
\set mcp_planning_user mcp_planning
\getenv mcp_planning_user MCP_PLANNING_DB_USER
\set mcp_planning_password mcp_planning
\getenv mcp_planning_password MCP_PLANNING_DB_PASSWORD

SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', :'mcp_compound_user', :'mcp_compound_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'mcp_compound_user') \gexec
SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', :'mcp_properties_user', :'mcp_properties_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'mcp_properties_user') \gexec
SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', :'mcp_knowledge_user', :'mcp_knowledge_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'mcp_knowledge_user') \gexec
SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', :'mcp_formulation_user', :'mcp_formulation_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'mcp_formulation_user') \gexec
SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', :'mcp_templates_user', :'mcp_templates_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'mcp_templates_user') \gexec
SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', :'mcp_numerics_user', :'mcp_numerics_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'mcp_numerics_user') \gexec
SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', :'mcp_planning_user', :'mcp_planning_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'mcp_planning_user') \gexec
ALTER ROLE :"mcp_numerics_user" NOINHERIT;
ALTER ROLE :"mcp_planning_user" NOINHERIT;

SELECT format('CREATE DATABASE %I OWNER %I', 'sextans_mcp_compound', :'mcp_compound_user')
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'sextans_mcp_compound') \gexec
SELECT format('CREATE DATABASE %I OWNER %I', 'sextans_mcp_properties', :'mcp_properties_user')
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'sextans_mcp_properties') \gexec
SELECT format('CREATE DATABASE %I OWNER %I', 'sextans_mcp_knowledge', :'mcp_knowledge_user')
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'sextans_mcp_knowledge') \gexec
SELECT format('CREATE DATABASE %I OWNER %I', 'sextans_mcp_formulation', :'mcp_formulation_user')
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'sextans_mcp_formulation') \gexec
SELECT format('CREATE DATABASE %I OWNER %I', 'sextans_mcp_templates', :'mcp_templates_user')
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'sextans_mcp_templates') \gexec
SELECT format('CREATE DATABASE %I OWNER %I', 'sextans_mcp_numerics', :'mcp_numerics_user')
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'sextans_mcp_numerics') \gexec
SELECT format('CREATE DATABASE %I OWNER %I', 'sextans_mcp_planning', :'mcp_planning_user')
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'sextans_mcp_planning') \gexec

-- Each MCP role connects only to its own database; the shared sextans database
-- is reserved for the control plane and the agent runtime.
REVOKE ALL ON DATABASE sextans FROM PUBLIC;
GRANT CONNECT ON DATABASE sextans TO :"control_plane_user", :"agent_runtime_user";
REVOKE ALL ON DATABASE sextans_mcp_compound FROM PUBLIC;
GRANT CONNECT ON DATABASE sextans_mcp_compound TO :"mcp_compound_user";
REVOKE ALL ON DATABASE sextans_mcp_properties FROM PUBLIC;
GRANT CONNECT ON DATABASE sextans_mcp_properties TO :"mcp_properties_user";
REVOKE ALL ON DATABASE sextans_mcp_knowledge FROM PUBLIC;
GRANT CONNECT ON DATABASE sextans_mcp_knowledge TO :"mcp_knowledge_user";
REVOKE ALL ON DATABASE sextans_mcp_formulation FROM PUBLIC;
GRANT CONNECT ON DATABASE sextans_mcp_formulation TO :"mcp_formulation_user";
REVOKE ALL ON DATABASE sextans_mcp_templates FROM PUBLIC;
GRANT CONNECT ON DATABASE sextans_mcp_templates TO :"mcp_templates_user";
REVOKE ALL ON DATABASE sextans_mcp_numerics FROM PUBLIC;
GRANT CONNECT ON DATABASE sextans_mcp_numerics TO :"mcp_numerics_user";
REVOKE ALL ON DATABASE sextans_mcp_planning FROM PUBLIC;
GRANT CONNECT ON DATABASE sextans_mcp_planning TO :"mcp_planning_user";

\connect sextans_mcp_knowledge
CREATE EXTENSION IF NOT EXISTS vector;

\connect sextans
CREATE EXTENSION IF NOT EXISTS pg_trgm;
