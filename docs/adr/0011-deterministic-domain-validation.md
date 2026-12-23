# Deterministic domain validation with atomic artifact publication

---
status: accepted
extends: ADR-0007, ADR-0008
---

MCP domain services are not only action providers: they are the deterministic reality-check boundary for proposals made by probabilistic agents. Agents remain free to choose their workflow, but molecular structures, formulations, process parameters and other encodable domain claims are checked by fixed code rather than accepted because an explanation sounds plausible. "System 0" is a useful analogy for this fast, deterministic constraint layer, but it is not a new agent or a guarantee of universal scientific correctness.

Validation and authoritative artifact publication form one domain operation. An agent submits a proposal; the domain service validates the exact input against a versioned rule set and, only when every applicable hard constraint passes, publishes the artifact and its validation report as one atomic business outcome. A standalone validation result is evidence, not a reusable publication credential. Failed, indeterminate, stale or out-of-scope validation publishes no verified candidate. This prevents an agent from skipping validation, reusing another input's pass result, editing after validation or claiming a pass that the service never issued.

Validation outcomes distinguish transport/authorization/input errors, hard-constraint failures, warnings, and indeterminate or unsupported claims. A successful MCP call can carry a domain failure; `passed` means only that the submitted input passed the encoded rules at the recorded versions. It does not establish synthesizability, absolute safety, experimental success or coverage of unencoded science. Deterministically computable properties take precedence over agent-supplied values, conflicts are reported, and unavailable values remain attributed external data or indeterminate.

## Consequences

- Domain services own validation rules, input hashing, rule/calculation versions and the atomic validation-publication outcome. The control plane remains the authoritative business writer and exposes this operation without trusting an agent-supplied `passed` flag.
- Publishing uses the service's local transaction and idempotent operation state. Cross-service completion uses durable events and compensation; no fictitious distributed ACID transaction is claimed.
- Candidate artifacts distinguish verified, failed, indeterminate and unverified states. Failed or indeterminate proposals can remain visible as exploratory records but cannot be presented as verified candidates.
- Validation inputs, full findings, applicable scope, rule and implementation versions, input hashes and artifact identity enter the durable event history. Memory indexes may reference a validation but never replace its original report.
- MCP declarative events can report validation facts, but consumers enforce publication rules using authoritative domain state rather than trusting an event's bare pass flag.
- Teammates and any future sandbox receive no bypass. Human confirmation continues to govern consequential actions; domain validation is a complementary technical guardrail, not a substitute for user judgment.
