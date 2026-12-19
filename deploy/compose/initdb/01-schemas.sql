CREATE ROLE control_plane LOGIN PASSWORD 'control_plane';
CREATE ROLE agent_runtime LOGIN PASSWORD 'agent_runtime';
CREATE ROLE mcp_compound LOGIN PASSWORD 'mcp_compound';
CREATE ROLE mcp_knowledge LOGIN PASSWORD 'mcp_knowledge';
CREATE ROLE mcp_formulation LOGIN PASSWORD 'mcp_formulation';
CREATE ROLE mcp_templates LOGIN PASSWORD 'mcp_templates';

\connect sextans

CREATE EXTENSION IF NOT EXISTS vector;

CREATE SCHEMA identity AUTHORIZATION control_plane;
CREATE SCHEMA session AUTHORIZATION control_plane;
CREATE SCHEMA runtime_checkpoint AUTHORIZATION agent_runtime;
CREATE SCHEMA mcp_compound AUTHORIZATION mcp_compound;
CREATE SCHEMA mcp_knowledge AUTHORIZATION mcp_knowledge;
CREATE SCHEMA mcp_formulation AUTHORIZATION mcp_formulation;
CREATE SCHEMA mcp_templates AUTHORIZATION mcp_templates;

GRANT CONNECT ON DATABASE sextans TO control_plane, agent_runtime, mcp_compound, mcp_knowledge, mcp_formulation, mcp_templates;
GRANT CREATE ON DATABASE sextans TO agent_runtime, mcp_compound, mcp_knowledge, mcp_formulation, mcp_templates;
GRANT USAGE ON SCHEMA public TO control_plane, agent_runtime, mcp_compound, mcp_knowledge, mcp_formulation, mcp_templates;
