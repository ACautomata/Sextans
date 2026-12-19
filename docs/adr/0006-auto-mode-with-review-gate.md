# Auto mode with a review gate instead of per-step confirmation

Sessions default to auto mode: the agent plans and calls tools autonomously, and a human is involved only when the user clicks handoff, when the review gate escalates a tool call, or when the user sends a message (a per-session manual mode that confirms every tool call is available). Every MCP tool call passes a review node: a deterministic rules layer (capability whitelist, argument schema, tenant scope, sensitive fields, call-rate limit) followed by a pluggable LLM classifier returning allow, escalate or deny; escalate interrupts the graph for human confirmation, deny returns a structured reason to the agent, and every decision is audited. All three stages share one generic ReAct graph (agent → review → tools → agent, with a human gate node) and differ only by configuration; capabilities are progressively disclosed `SKILL.md` components that the agent activates on demand.

## Considered Options

- Confirming every tool call: rejected because routine screening runs dozens of read-only queries and per-step confirmation would make the workbench unusable.
- No review at all: rejected because out-of-scope or unsafe calls need a stop, and the customer requires an audit trail of tool calls and their review outcome.
- A fixed graph per stage: rejected because stage differences are configuration (available capabilities, prompt, handoff target, review policy), not different control flow.

## Consequences

- Interrupts use LangGraph `interrupt()` and resume with `Command(resume=...)`; resume requests carry an idempotency key (retries with the same key return the recorded run id) and a session runs at most one execution at a time. Status events are emitted before `interrupt.requested` so a confirmation can claim the session as soon as the gate card appears. Status events only apply when their run id matches the session's active run.
- A running session holds a lease (`SESSION_RUN_LEASE_SECONDS`, default 600s, above the runtime's 300s whole-run timeout, refreshed by the run's status events). This is the one deliberate exception to "one execution at a time": if the runtime dies or a run stops heartbeating for the whole lease, the next message may reclaim the session and start a new run; during and after that reclaim the stale run's events are ignored because its run id no longer matches the active run.
- Capability ids carry no version; suggested capabilities from a handoff document are pre-activated in the downstream session.
- The UI must present review outcomes in domain language (automatic review, needs your confirmation) and never expose classifier internals.
