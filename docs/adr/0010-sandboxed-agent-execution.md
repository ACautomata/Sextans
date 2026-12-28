# Future sandboxed Bash execution for agents

---
status: accepted
---

> **Scope confirmed 2026-12-28 (complemented by ADR-0017, no longer superseded):** this ADR governs the **draft / smoke Bash sandbox** (`代码沙箱`), exposed to the ReAct loop **only as a runtime `Bash` tool** backed by an outer sandbox adapter. It is where the main assistant writes code drafts and runs exploratory smoke tests; its outputs remain untrusted exploratory data and never count as formal numerical solving. Formal numerical jobs are submitted via `solve_model` on the `数值计算` MCP service to its formal `SolverBackend` (`srun`/`sbatch` model, ADR-0017). Every isolation, zero-credential, resource-limit and durable-audit requirement below applies unchanged to the Bash draft sandbox, and Bash tool calls must pass deterministic review rules and land in `session.tool_call` (marked `tool_name="Bash"`, never as the numerics MCP server). The original proposal wording below is retained as historical rationale; where it says a future replacement decision is needed, ADR-0017 now supplies the formal-solver counterpart.

Agents may eventually need a sandboxed Bash environment for exploratory computation, file transformation and other work that fixed MCP tools cannot express. This ADR reserves that direction without selecting a sandbox technology or adding it to the unified-agent implementation in ADR-0008 and ADR-0009. Bash execution is outside the scope of spec #113; a future implementation requires its own exploration and accepted replacement decision.

The sandbox must be an outer adapter behind an agent-facing execution interface. E2B is one candidate to investigate, not a selected dependency. Other candidates include locally isolated containers and microVMs. Selection must follow a fresh review of current vendor documentation and an explicit evaluation of private/offline deployment, data residency, control-plane dependencies, isolation boundaries, resource controls, snapshot/recovery behavior, availability and cost.

Sandbox output is untrusted exploratory data, not a verified domain artifact. Any future candidate molecule, formulation or experiment plan must pass the relevant deterministic validation-and-publication operation before entering the authoritative artifact collection. Sandbox execution must not bypass MCP authorization, human confirmation, tenant/task isolation, event recording or artifact guardrails.

## Requirements for the future exploration

- Default to no network, no host mounts, non-root execution, a read-only root filesystem and a separate temporary workspace per run.
- Enforce CPU, memory, process-count, wall-clock, output-size, disk and file-count limits; termination preserves the complete observable outcome.
- Do not inject runtime, database, Redis, cloud-account or internal-JWT credentials into images, environment variables or workspaces.
- Do not mount container-control sockets or share host PID, IPC or network namespaces; do not grant privileged mode or broad host capabilities.
- Isolate writable state by tenant and research task. Paths, object keys, networks and mounted references must not expose another task's data.
- Record commands, image digest, dependency locks, environment declarations, resource limits, exit status, stdout/stderr, file diffs and input/output hashes in the durable event history.
- Treat Bash as a high-risk tool with deterministic authorization and, where required, human confirmation. Being "inside a sandbox" is not itself an authorization decision.
- Scan and bound file outputs before making them readable through authorized references. A sandbox file never becomes a formal artifact merely because the agent says it is valid.
- Preserve reproducibility evidence for the environment and inputs. Arbitrary dynamic scripts are not labeled deterministic merely because their trajectory was recorded.

## Consequences

- No sandbox service, E2B dependency, public execution API or deployment component is authorized by this proposed ADR.
- Future work must define the execution interface and threat model before choosing E2B or another provider.
- If private/offline requirements cannot be met by a candidate, it is not eligible for the default deployment even if its hosted developer experience is attractive.
- The current spec continues with domain MCP tools, deterministic validation, durable event history and asynchronous teammates; it does not wait for sandbox exploration.
