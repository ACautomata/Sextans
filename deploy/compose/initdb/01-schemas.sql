CREATE ROLE control_plane LOGIN PASSWORD 'control_plane';
CREATE ROLE agent_runtime LOGIN PASSWORD 'agent_runtime';
CREATE ROLE mcp_compound LOGIN PASSWORD 'mcp_compound';

\connect sextans

CREATE SCHEMA identity AUTHORIZATION control_plane;
CREATE SCHEMA session AUTHORIZATION control_plane;
CREATE SCHEMA runtime_checkpoint AUTHORIZATION agent_runtime;
CREATE SCHEMA mcp_compound AUTHORIZATION mcp_compound;

GRANT CONNECT ON DATABASE sextans TO control_plane, agent_runtime, mcp_compound;
GRANT CREATE ON DATABASE sextans TO agent_runtime, mcp_compound;
GRANT USAGE ON SCHEMA public TO control_plane, agent_runtime, mcp_compound;
