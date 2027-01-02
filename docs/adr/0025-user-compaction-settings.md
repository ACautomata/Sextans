# User-level context compaction settings with context usage reporting

> Numbering note: this decision is recorded as ADR-0025 because ADR numbers 0020–0023 are reserved by issue #226 for `0020-mcp-owned-databases`, `0021-log-first-memory-in-runtime`, `0022-remove-legacy-stage-architecture` and possibly `0023` (numerical evidence gate removal). It records the compaction-settings half of issue #238 (`Spec: 管理员独立管理端（企业文档录入 + 审计日志）+ 用户级上下文压缩设置`). Its target state is the state after issue #226 (log-first memory in the runtime with the `<memory_l0>` read-only injection block, control-plane migrations rewritten as a clean baseline); it must be implemented after #226 has merged and must not be implemented against the pre-#226 tree.

---
status: accepted
extends: ADR-0018
---

ADR-0018's automatic compaction stays deterministic and unchanged: before each model call the runtime checks the context budget and, over the trigger fraction, replaces covered older history with a SQL-materialized context projection plus a verbatim tail; there is no LLM summarization. This decision exposes the two fractions as per-user settings (trigger fraction and tail fraction), keeps input budget and context window as system configuration, stores one settings record per user in the control plane, lets the runtime read it through an internal API with a short cache before each model call, and adds context-usage reporting (runtime → control-plane internal API → SSE → context panel).

## Decision

- **No new compaction mechanism.** ADR-0018's algorithm is not modified: deterministic SQL-materialized context projection, verbatim tail cut at complete tool-call/result boundaries, session-scoped archive retrieval, no LLM summary, no extra LLM calls, no background precompute. Defaults remain trigger fraction 0.70 and tail fraction 0.20; those defaults are also the fallback whenever no user setting exists or the setting cannot be read.
- **One setting per user, shared by all research tasks.** A user has one compaction setting that applies to every research task they own. There is no per-task override and no administrator-level global default.
- **Storage.** The setting lives in a user-preference table in the control plane's `sextans` database, owned by the control plane. Its migration is added after the clean control-plane migration baseline rebuilt by #227; no compatibility migration for old data is written.
- **Only two configurable fields.** 压缩阈值 (`trigger_fraction`) and 保留比例 (`tail_fraction`). Validation: `0 < tail_fraction < trigger_fraction ≤ 100%`; values that are non-numeric, out of range, or have tail ≥ trigger are rejected with a Chinese reason. The input budget and the context window are shown read-only and are not editable — they come from system configuration, and editing them would break the existing invariant that input budget plus max output fits the window.
- **Effect timing.** A change takes effect on the next model call; projections already generated are not rolled back or rebuilt, and the compaction breaker state is not reset. Changing settings does not trigger an immediate compaction.
- **Runtime read with short cache.** Before each model call the runtime reads the current user's compaction setting from a control-plane internal API (internal JWT, following the existing goal-budget metering internal route pattern) and caches it briefly (seconds-level TTL, tolerating brief staleness). If the read fails, the runtime falls back to the defaults 0.70 / 0.20, logs a warning and does not block the model call.
- **Context-usage definition.** Context usage is the token estimate of the fully assembled prompt before each model call, including the read-only injected memory block (after #226 the `<memory_l0>` block), tool schemas and message history, compared with the input budget to decide whether compaction is triggered. The L0 memory budget is not exposed as part of usage.
- **Usage reporting and SSE.** Before each model call the runtime reports the estimated context usage to the control plane through an internal API; the control plane records it and pushes it to the frontend as an SSE event (reusing the existing event envelope and replay mechanism). A reporting failure logs a warning and does not affect the model call.
- **UI placement.** The 上下文面板 gains a 「上下文用量与压缩」 block at its top: a context-usage progress bar (current usage / input budget), the trigger-fraction line, a tail-fraction marker, and an edit form/dialog for the two configurable fields. Input budget and context window are displayed read-only. UI copy uses the GLOSSARY terms only (上下文用量, 输入预算, 上下文压缩, 压缩阈值, 保留比例) and contains no internal/framework terms.

## Considered Options

- **Per-task settings or an administrator global default.** Rejected: unnecessary complexity; the user decided on one setting per user covering all research tasks.
- **Storing the setting in the runtime's own schema.** Rejected: user preferences belong to the control plane (the identity/preference owner and the API the UI talks to); the runtime reads them over an internal API rather than owning a second copy.
- **Making the input budget or context window user-editable.** Rejected: they are system configuration tied to the model window; exposing them would let a user break the budget/output invariant.
- **Adopting LLM summarization or another compaction algorithm to give users more knobs.** Rejected: ADR-0018's deterministic mechanism is the accepted baseline; this decision only exposes its two fractions.

## Consequences

- The runtime gains two internal calls around each model call (read setting, report usage), with a short cache for the read and best-effort failure handling for both; neither can block the model call.
- The control plane gains a user-preference table, a preferred-settings read API for the runtime and an internal usage-reporting endpoint, plus a new SSE event consumed by the web app.
- Projections remain valid across setting changes; the displayed usage and trigger line always reflect the full assembled prompt, the same quantity the compaction trigger compares against.
- GLOSSARY gains 上下文用量, 输入预算, 上下文压缩, 压缩阈值 and 保留比例; ADR-0018's algorithm and defaults stay in force.
