# Django control plane with a standalone LangGraph runtime

> **历史语境（#126 清理）**：本文记录首版三阶段 ReAct graph 与交接架构。新研发任务使用 ADR-0008 的统一研发任务主助手与异步协作者，不再按阶段配置 graph 或创建新交接；历史阶段会话只读保留。文中的三阶段配置、handoff target 与 `session creation + handoff + outbox` 仅描述历史架构；`Session.id = thread_id`、控制面/runtime 边界与独立 schema 的设计仍适用于统一研发任务。

The control plane is a Django modular monolith and the sole writer of business data; agent orchestration runs in a separate `agent-runtime` service (FastAPI + LangGraph OSS) that hosts one generic ReAct graph configured for the three stages and checkpoints with `AsyncPostgresSaver` in its own schema. The control plane calls the runtime over internal REST with short-lived JWTs, proxies the SSE stream to the browser, and consumes runtime events from Redis Streams to persist messages, tool calls and artifacts; the runtime never writes business tables. This keeps the async streaming and checkpoint lifecycle of LangGraph out of Django's request model, lets the runtime scale and be released independently, and keeps session creation + handoff + outbox in one Django transaction.

## Considered Options

- Embedding LangGraph inside Django: rejected because streaming runs, `interrupt()`/resume and checkpointer setup conflict with Django's synchronous request lifecycle and would couple agent iteration to control-plane releases.
- Self-hosted LangGraph Agent Server (formerly LangGraph Platform): rejected because it requires a license key, ships without authentication by default and phones home, which does not fit air-gapped on-premise delivery.
- One graph per stage: rejected; the three stages share one generic ReAct graph and differ only by configuration (available capabilities, system prompt, handoff target, review policy).

## Consequences

- `Session.id` is the LangGraph `thread_id` (1:1); checkpoints live in `runtime_checkpoint`, business tables in `identity`/`session`.
- Runtime emits events to Redis Streams (`session:{id}:events`); the control plane is the authority that turns them into `Message`/`ToolCall`/`Artifact` rows and replays them for SSE `Last-Event-ID`.
- Two Python deployables plus the MCP servers share one PostgreSQL instance and one Redis, each with its own schema and DB role.

## Compatibility of the run claim migration

Control-plane migration `session_db.0013_session_run_claimed_at` adds a nullable column and copies `updated_at` into empty claims on running sessions. Its reverse data step intentionally does nothing. Django then reverses `AddField` by dropping the column. Clearing every claim in the data step would also overwrite claims written after deployment, with no way to distinguish them from the backfill. Keep the applied migration and its reverse path intact. Coordinate a schema rollback with stopping writers, as dropping the column loses those timestamps.
