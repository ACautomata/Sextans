# Auto mode with a review gate instead of per-step confirmation

Sessions default to auto mode: the agent plans and calls tools autonomously, and a human is involved only when the user clicks handoff, when the review gate escalates a tool call, or when the user sends a message (a per-session manual mode that confirms every tool call is available). Every MCP tool call passes a review node: a deterministic rules layer (capability whitelist, argument schema, tenant scope, sensitive fields, call-rate limit) followed by a pluggable LLM classifier returning allow, escalate or deny; escalate interrupts the graph for human confirmation, deny returns a structured reason to the agent, and every decision is audited. All three stages share one generic ReAct graph (agent → review → tools → agent, with a human gate node) and differ only by configuration; capabilities are progressively disclosed `SKILL.md` components that the agent activates on demand.

## Considered Options

- Confirming every tool call: rejected because routine screening runs dozens of read-only queries and per-step confirmation would make the workbench unusable.
- No review at all: rejected because out-of-scope or unsafe calls need a stop, and the customer requires an audit trail of tool calls and their review outcome.
- A fixed graph per stage: rejected because stage differences are configuration (available capabilities, prompt, handoff target, review policy), not different control flow.

## Consequences

- Interrupts use LangGraph `interrupt()` and resume with `Command(resume=...)`; resume requests carry an idempotency key and a session runs at most one execution at a time.
- Capability ids carry no version; suggested capabilities from a handoff document are pre-activated in the downstream session.
- The UI must present review outcomes in domain language (automatic review, needs your confirmation) and never expose classifier internals.
