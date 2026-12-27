# Durable event history beneath a thin agent loop

---
status: accepted
extends: ADR-0003, ADR-0005
---

Every input from outside an agent loop and every observable runtime fact enters one logical event model. User messages, model requests and responses, tool lifecycle, synchronous and asynchronous MCP replies, teammate activity, agent-to-agent messages, human decisions and memory operations all use the same event envelope and durable history. The complete append-only trajectory is authoritative for what happened; transactional business projections are authoritative for current state. This is not pure event sourcing and does not require a distributed transaction across models, MCP servers, databases and object storage.

The main ReAct loop contains no logging, checkpoint, SQL, memory, task-board or message-delivery responsibilities. Runtime infrastructure durably captures interactions and checkpoints around it. A run consumes a triggering event, performs model/tool iterations, and then replies, waits or pauses. Async MCP operations return an operation identity and complete through later events. A teammate completion, user message or tool completion enqueues a wakeup; a busy research task never starts a concurrent main loop. Redis Streams remains a replaceable transport and replay mechanism, not the durable event archive.

The complete model/API interaction must be retained regardless of size: supplied messages, returned content and exposed reasoning fields, tool arguments and untruncated results, usage, errors, retries, actor identities and context-trimming decisions. Hidden model reasoning that the provider does not expose is not claimed or reconstructed. Context windows and prompts may be trimmed copies, but trimming never changes the archive. Existing audit purge and Redis retention do not apply to runtime trajectories; ordinary users and agents cannot delete them. Any future legal erasure requires a separate compliance mechanism such as cryptographic erasure, not archive mutation.

Three agent-operated memory layers sit above the archive. Versioned hot notes hold current goals, hypotheses, unresolved questions, retrieval syntax and reusable query templates. A SQL memory index contains deliberately created semantic bookmarks with reasons, tags, summaries and references to one or more raw records. The raw-record layer is the immutable full trajectory. Agents decide when to write notes and indexes and when to retrieve them; the system does not automatically label every record important. A tool may emit a `memory.index.suggested` event, delivered as an ignorable hint, but only the agent creates the index. Memory and collaboration are separate MCP capability services rather than additional graph nodes.

## Event and transaction protocol

- Every event has an ID, research-task ID, actor, monotonic per-task sequence, causal and correlation IDs, occurrence time and schema version. Per-task order does not depend on synchronized service clocks.
- External input is first durably received in an Inbox. A consumer validates that it has not been handled, updates transactional state and writes an Outbox row in one local ACID transaction. Relays provide at-least-once delivery; consumers and side-effecting operations use idempotency keys.
- A batch of ReAct tool calls is not a transaction. Each external call has its own result. Only explicitly grouped local database changes are atomic; cross-service failures use persisted operation state, retry and compensation rather than XA or fictitious rollback.
- Security decisions read authoritative transactional state with version checks. Memory indexes and board read models may be eventually consistent.
- Large raw payloads are staged in object storage with a content hash. Their archive metadata, object locator, sequence and completion marker are committed in PostgreSQL before the record becomes searchable or deliverable. Staging and object upload are not described as one ACID transaction; reconciliation detects incomplete or orphaned objects.
- Archive persistence is fail-closed. The system does not silently degrade to checkpoint-only or Redis-only recording. If a model result cannot be archived after retry, subsequent tool side effects stop and the run reports an infrastructure failure.
- Events and transactional state are sufficient to recover main and teammate runs. Successful external operations are located by idempotency key rather than repeated. Checkpoints are optional recovery accelerators, not a second business source of truth.
- A stop records the observed main run ID in a control event, including an empty target when there is nothing to cancel. It never wakes the assistant. Retries, including requests with pre-upgrade keys for this task, may cancel only the original run. For a wait without a run ID the conditional local cancellation and the processed receipt commit together.
- A negative runtime reply can arrive before registration. Keep the claim and accept its status events. The relay retires undelivered requests with a matching stop. Publishing or retiring a request renews the matching owner's lease once because an earlier attempt may have started remotely and lost its acknowledgement. Once no delivery is pending and the lease has expired, a subsequent stop or the Inbox worker can clear the lost owner and allow queued input to run. The worker checks under the task row lock. A direct stop checks the observed owner, state and lease in one update, using the row timestamp when there was no lease.
- Read-only SQL executes against restricted views with injected tenant, task and role scope, a read-only transaction, statement and result limits. DDL, DML, multiple statements, cross-schema access and external capabilities are denied. Dedicated tools write notes and indexes.

## Considered Options

- Identifying tool calls by their position in a model response: the position is useful only for collecting fragments within that response. Preserve provider IDs. When one is missing, assign a fresh ID once per completed call and carry it through the assistant message, tool result, lifecycle events and recovery. Keep the provider's original wire response intact, including any missing fields. Never derive a new ID while replaying an identified call.

- Treating checkpoints, Redis events or truncated model messages as the original trajectory: rejected because checkpoints are optimization state, Redis has retention limits, and prompt-sized tool results lose information needed for later retrieval and audit.
- Pure event sourcing for all current state: rejected as an unnecessary migration. Durable events coexist with transactional current-state projections.
- A global transaction spanning multiple MCP calls: rejected because external calls cannot be atomically rolled back. Local transactions and explicit compensation provide truthful failure semantics.
- Automatically summarizing or indexing every event: rejected because it hides the distinction between complete system recording and deliberate agent memory. Raw recording is automatic; semantic indexing is agent-controlled.
- Unrestricted SQL over runtime and business schemas: rejected because model-generated SQL must not bypass tenant, task or role authorization.

## Consequences

- ADR-0005 remains the transport decision, but its outbox is no longer the complete runtime-history archive. ADR-0003 remains the deployment and checkpoint decision, subject to this ADR's archive-first recovery rule.
- MCP tools use a common result envelope for returned data and declarative events. Runtime translates those declarations into system events without understanding their domain semantics.
- Main and teammate trajectories share the archive and differ by actor identity. Users can inspect summaries while authorized tools retrieve complete original records.
- Functional acceptance includes recovering an oversized tool result through an agent-created SQL index after its prompt copy has been trimmed, verifying archive order and hashes, recovering without duplicate side effects, and confirming that note/index changes never mutate raw events.
- Deterministic domain proposals and authoritative artifact publication follow ADR-0011; the agent loop and event transport never treat an MCP transport success or agent-supplied pass flag as domain validation.
