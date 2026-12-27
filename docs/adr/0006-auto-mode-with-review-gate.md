# Auto mode with a review gate instead of per-step confirmation

> **历史语境（#126 清理）**：本文记录首版三阶段会话与交接设计。新研发任务不再由用户点击 handoff 推进，也不存在下游会话或由交接文档预置能力；统一研发任务由主助手与按需创建的异步协作者组成，审核与确认规则继续适用，历史阶段会话只读保留。下文中的 handoff 触发点、三阶段共用 graph 与交接预置能力仅描述历史架构。

Sessions default to auto mode: the agent plans and calls tools autonomously, and a human is involved only when the user clicks handoff, when the review gate escalates a tool call, or when the user sends a message (a per-session manual mode that confirms every tool call is available). Every MCP tool call passes a review node: a deterministic rules layer (capability whitelist, argument schema, tenant scope, sensitive fields, call-rate limit) followed by a pluggable LLM classifier returning allow, escalate or deny; escalate interrupts the graph for human confirmation, deny returns a structured reason to the agent, and every decision is audited. All three stages share one generic ReAct graph (agent → review → tools → agent, with a human gate node) and differ only by configuration; capabilities are progressively disclosed `SKILL.md` components that the agent activates on demand.

## Considered Options

- Confirming every tool call: rejected because routine screening runs dozens of read-only queries and per-step confirmation would make the workbench unusable.
- No review at all: rejected because out-of-scope or unsafe calls need a stop, and the customer requires an audit trail of tool calls and their review outcome.
- A fixed graph per stage: rejected because stage differences are configuration (available capabilities, prompt, handoff target, review policy), not different control flow.

## Consequences

- Interrupts use LangGraph `interrupt()` and resume with `Command(resume=...)`. Retries with the same idempotency key return the recorded run ID. A research task admits one main run at a time alongside independent teammate runs (ADR-0008). Status events precede `interrupt.requested` so a confirmation can claim the session as soon as the gate card appears. Replaying a request with the same interrupt ID and unchanged tenant, task, user, actor, run and reviews leaves the existing confirmation intact.
- Main assistant decisions must match the interrupted owner when accepted and again when dispatched. When a completed turn releases its interrupted lease, a processed `main.interrupt_released` event preserves the gate's run ID in the same transaction. A stale decision cannot wake a waiting task or claim a new run. The compatibility path for unrecorded gates cannot bypass a pending main confirmation. Teammates resume through their own actor-scoped Outbox.
- Once tool execution starts, its actual arguments take precedence over a replay of the original review.
- A running session holds a lease (`SESSION_RUN_LEASE_SECONDS`, default 600s, above the runtime's 300s whole-run timeout). Heartbeats advance it monotonically using the event time capped at local receipt time. Replaying a past heartbeat cannot keep a lost run alive. If the runtime dies or stops heartbeating for the whole lease, a new run can reclaim the session.
- In the main session projection, run ownership guards status changes from `session.status` and the return to idle on `error`. A named run must match the active run unless a writable session is still initializing and adopting its first run. A late error cannot release a newer run, but its `run.failed` audit fact is still recorded once under ADR-0005. Messages, tool calls, artifacts, confirmations and teammate events retain their own identity and authorization checks. The main run ID does not filter all of these events.
- Capability ids carry no version; suggested capabilities from a handoff document are pre-activated in the downstream session.
- The UI must present review outcomes in domain language (automatic review, needs your confirmation) and never expose classifier internals.
