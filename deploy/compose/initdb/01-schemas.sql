CREATE ROLE control_plane LOGIN PASSWORD 'control_plane';
CREATE ROLE agent_runtime LOGIN PASSWORD 'agent_runtime';

\connect sextans

CREATE SCHEMA identity AUTHORIZATION control_plane;
CREATE SCHEMA session AUTHORIZATION control_plane;
CREATE SCHEMA runtime_checkpoint AUTHORIZATION agent_runtime;

GRANT CONNECT ON DATABASE sextans TO control_plane, agent_runtime;
GRANT CREATE ON DATABASE sextans TO agent_runtime;
GRANT USAGE ON SCHEMA public TO control_plane, agent_runtime;
