-- Idempotent role provisioning for restored and legacy databases.
-- Existing role passwords are deliberately preserved; no privileges are revoked.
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

SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', :'control_plane_user', :'control_plane_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'control_plane_user') \gexec
SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', :'agent_runtime_user', :'agent_runtime_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'agent_runtime_user') \gexec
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
