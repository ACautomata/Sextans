# Django control plane with a standalone LangGraph runtime

The control plane is a Django modular monolith and the sole writer of business data; agent orchestration runs in a separate `agent-runtime` service (FastAPI + LangGraph OSS) that hosts one generic ReAct graph configured for the three stages and checkpoints with `AsyncPostgresSaver` in its own schema. The control plane calls the runtime over internal REST with short-lived JWTs, proxies the SSE stream to the browser, and consumes runtime events from Redis Streams to persist messages, tool calls and artifacts; the runtime never writes business tables. This keeps the async streaming and checkpoint lifecycle of LangGraph out of Django's request model, lets the runtime scale and be released independently, and keeps session creation + handoff + outbox in one Django transaction.

## Considered Options

- Embedding LangGraph inside Django: rejected because streaming runs, `interrupt()`/resume and checkpointer setup conflict with Django's synchronous request lifecycle and would couple agent iteration to control-plane releases.
- Self-hosted LangGraph Agent Server (formerly LangGraph Platform): rejected because it requires a license key, ships without authentication by default and phones home, which does not fit air-gapped on-premise delivery.
- One graph per stage: rejected; the three stages share one generic ReAct graph and differ only by configuration (available capabilities, system prompt, handoff target, review policy).

## Consequences

- `Session.id` is the LangGraph `thread_id` (1:1); checkpoints live in `runtime_checkpoint`, business tables in `identity`/`session`.
- Runtime emits events to Redis Streams (`session:{id}:events`); the control plane is the authority that turns them into `Message`/`ToolCall`/`Artifact` rows and replays them for SSE `Last-Event-ID`.
- Two Python deployables plus the MCP servers share one PostgreSQL instance and one Redis, each with its own schema and DB role.
