# Auto-compact with deterministic SQL context projection and session-scoped archive retrieval

> Numbering note: this decision was drafted as `0017-auto-compact-deterministic-sql-projection` on an earlier commit. Because ADR-0017 is occupied on the main branch by `0017-numerical-compute-mcp.md`, the durable decision is recorded as ADR-0018; references to the auto-compact ADR-0017 draft refer to this ADR-0018. This ADR explicitly records the supersession of scoped ADR-0009 and ADR-0015 principles and the exact side-effect boundary of automatic retrieval and automatic compaction (review hard finding: silent override).

---
status: accepted
extends: ADR-0008, ADR-0009, ADR-0015
supersedes: ADR-0009 only for automatic read-only retrieval context injection (not agent-initiated retrieval or note/index authoring), ADR-0015 only for the pre-model compaction assembly hook (not per-call prompt-copy formatting)
related: ADR-0020, ADR-0021, ADR-0023
---

> **Status note (2027-01-02):** Auto-compact and the deterministic projection mechanism remain accepted. The L0 hot-note terminology in the archive below is replaced by pinned memory cards (ADR-0021); the `mcp_memory` schema, its grants and the `raw_archive_canonical_scoped` view mentioned in the archive were removed by ADR-0020 / ADR-0021.

Auto-compact in the ReAct loop is deterministic in its default path: before each model call the runtime checks the message budget and, when over the configured trigger fraction, replaces the covered older history with a SQL-materialized context projection plus a verbatim tail and a session-scoped retrieval route into the canonical raw archive. The raw archive remains the immutable source of truth; checkpoints remain the recovery state; projection records and `context.compacted` archive records are derived, verifiable artifacts. LLM summarization, prune-before-summarize and background precompute are not part of the v1 default path; they are re-evaluated only after measurement with a real summarizer and real archive data.

## Decision

- **Trigger and timing.** The check runs synchronously before every model call (`AgentModelCall` / prompt assembly), including the next model call inside a tool loop after a tool result; it is not limited to run boundaries. When the prompt exceeds the trigger fraction of the message budget, compaction runs before the request that is about to be sent; a completed compaction applies to that same model call. Reactive overflow handling (a provider context-window error precisely matched by `ProviderOverflowPolicy`, never generic 4xx/5xx, timeout, rate limit or parameter errors) forces one retry through the same compaction path (`view_for(..., force=True)`), at most one retry (at most two provider calls total), with no duplicate observation appends and no extra normal LLM calls; non-overflow exceptions are recorded and re-raised unchanged after the first call.
- **Budget defaults.** Default trigger fraction is 0.70 of the message budget and the verbatim tail keeps the newest 0.20 of the message budget; both are configuration values. The tail is selected from complete whole verbatim blocks cut only at boundaries between complete tool-call/result blocks (never text-shrunk inside a block); it never splits an unanswered tool call, an active `pending_waits` operation or an interrupt. The retained tail is the exact normalized checkpoint suffix `messages[tail_start_index:]`, so a subsequent untriggered call at the same watermark (`messages[offset:]`) returns byte-identical tail messages. When an oversized single tail block makes the verbatim projection+tail view exceed the input budget, the compaction hook returns a safe fallback (previous projection view or `ContextBudget.fit` deterministic trim) without persisting/activating that candidate, emitting `context.compaction.failed`, or counting a circuit failure. `model.request` snapshots are excluded from the searchable/compactable canonical history.
- **Projection content.** The projection contains the head opening (initial task/request context), a constraint ledger (user constraints, confirmed decisions and goal state) and evidence excerpts, each with `raw_record_id` / sequence references and the covered archive range (`from_seq..to_seq`). The tool-call skeleton has no measured recall benefit and is omitted from the injected projection by default; it may be retained as audit metadata. Deterministic extraction/matching is versioned so a projection can be re-derived.
- **Persistence and switch safety.** The projection is a derived record persisted in PostgreSQL (projection + slots, keyed by thread/session, with covered archive range, content hash and algorithm version), and each compaction appends a `context.compacted` raw-archive record with the covered range, replaced/kept items, projection hash and version. Checkpoint `messages` are never rewritten by compaction; the model prompt is assembled from the system block, the projection and the retained tail after the watermark. A new projection becomes visible only after it is persisted and validated; on failure the runtime keeps the previous view or falls back to deterministic prompt trimming. Checkpoint recovery, interrupt and async-operation semantics are unchanged.
- **Archive retrieval.** Models get session-scoped retrieval over canonical raw archive records — search, read-by-id, read window and restricted read-only SQL — so compacted content can be recovered without a pre-built memory index. The default lexical index is an application-built CJK overlapping-bigram `tsvector` GIN index; `pg_trgm` may be offered as a higher-lexical-recall option where its latency is acceptable; default reads use `pg_trgm`-style ILIKE, bigram search or read-by-id/window. Unpinned memory cards stay deliberate agent-created semantic bookmarks, not the only way to reach the archive. `pgvector` is not enabled until it is measured with the real embedding model.
- **No LLM summary in v1.** The structured LLM summary (B) and the mixed prune-then-summarize path (C) are not default. If a future version adopts summarization, it must run after any deterministic pruning, never before, must keep evidence/constraint slots outside prunable input, and must pass a re-measurement with a real summarizer and a production-like raw archive. Background precompute is also not in v1.
- **Memory cards and L0.** The active + pinned memory cards are auto-injected read-only into the `memory_l0` block at the front of the system prompt (ordered by kind then key, with snapshot version and provenance; budget checked at write time, never truncated at injection), while agents still write and revise cards through `memory_write`; the system never silently rewrites an agent-owned card. Unpinned cards remain deliberate agent-created L1 bookmarks. Automatic card authoring remains out of scope. (Issue #231 switched the L0 block from the legacy hot-note path to pinned memory cards.)
- **Chosen operational defaults.** Trigger fraction 0.70, tail fraction 0.20; synchronous compaction target p95 <= 500 ms with zero added provider token cost in the default path (measured local p50 24 ms / p95 52 ms); a manual compaction endpoint uses the same path (optional focus instructions); model-initiated window switching and cross-task/cross-session transfer are out of scope for v1.
- **Budget gate, hot-note isolation and tail trim audit (2026-12-29 PR #203 review follow-up).** Every model-visible projection view (new candidate, untriggered reuse or previous-view fallback) must satisfy `estimate_prompt_tokens(system, schemas, view_messages) <= input_budget_tokens` including tool-schema tokens; the pre-persistence gate, persisted `ProjectionValidator` token check and `_previous_view` bounding share `ContextBudget.estimate_prompt_tokens`, and a candidate that cannot fit with schemas falls back to a budget-fitting previous view or deterministic trim without activation or `context.compacted` (nor discards schema tokens from `_fit_compaction_system`). Memory-card L0 reads and rendering are optional: reader exceptions or malformed content log a warning and omit the `<memory_l0>` block without failing the model turn or manual compaction. Retained-tail prompt copies in any projection view are compared against checkpoint `messages[tail_start_index:]` with the same `TrimDecision` audit as deterministic trimming, so any prompt-side tail truncation or omission appends `context.trimmed` and records `context_trim_record_ids` / `prompt_trimmed=true` (failing closed with `ArchiveUnavailable` when a shortened reference is missing).
- **Versioned migrations and controlled backfill (2026-12-29 review follow-up).** All projection tables and indexes live in the runtime-owned `runtime_checkpoint` schema and are managed by `PostgresProjectionMigrator` (`compaction_migrations.py`) with a `context_projection_migration` ledger (version, name, applied_at), `IF NOT EXISTS` idempotent `CREATE` statements, `pg_advisory_xact_lock` and one transaction per step; existing tables created by earlier runtime `setup()` are adopted unchanged. `PostgresProjectionRepository.setup()` (runtime startup) delegates to `migrate()`, so deployment order and `agent_runtime` least privilege are unchanged (no new roles, grants, `session`-schema rights or revoked privileges). Rollback is `rollback(target=...)` (0 drops projection tables, 1 reverts later steps); upgrade and rollback are repeatable and ledger-tracked. Controlled backfill is exposed both as the internal `runtime:projection_rebuild`-scoped route `POST /internal/sessions/{session_id}/projections/backfill` and as the typed task module `runtime.app.projection_tasks` (`main` composition root) invoked by root `make` targets `migrate-projections` and `backfill-projections`; the Makefile contains no task logic. Backfill is explicit (session_id/thread_id, optional sequence ranges, optional algorithm version), deterministic and repeatable (same `projection_id` + `content_hash`, first run `inserted=true`, later runs `inserted=false`), never writes raw archive rows, only activates the active pointer when `activate=true` is explicitly requested, and offers `dry_run=true` (with `activate=true` rejected) which builds and verifies candidates without any projection, slot, active-pointer, circuit or archive writes.


- **Derived archive search decoupling, parser symmetry and backfill skip/report (2026-12-29 PR #203 review follow-up, F004/F006/F007).** Writes to the derived, rebuildable `session.raw_archive_search_entry` projection are never part of the canonical `complete_raw_archive_record` transaction in either `PostgresArchiveRecorder` (runtime) or `DjangoRawArchiveRepository` (control plane): each derived insert runs in its own transaction (Django savepoint inside nested `atomic`) after completion commits, and any failure (missing table, missing `agent_runtime` INSERT grant, or row error) is caught and logged as a warning leaving a backfillable gap rather than failing closed or raising `RawArchiveUnavailable`. Canonical archive append (`ArchiveCapture`) stays fail-closed on canonical failures only, and runtime startup readiness intentionally probes `raw_archive_record` (canonical) only so control-plane migration 0031/grant version skew never blocks runs or boot. Backfill (`BackfillRawArchiveSearch`) pages by `(session_id, sequence)` keyset cursor, skips and counts missing objects (`missing_final_object`), hash mismatches (`hash_mismatch`) and undecodable objects (`unreadable_object`) with per-item warning logs and an anomaly report (`RawArchiveSearchBackfillReport(indexed, skipped, anomalies)`), continues indexing later records in the same and subsequent runs, and prints the summary and skipped items in `backfill_raw_archive_search`. Tokenization in `CjkBigramTokenizer` restricts ASCII runs to `[A-Za-z0-9_]+` (splitting `.`, `/`, `+`, `-`, etc.) so `document_text` (`to_tsvector('simple', ...)` at index time in recorder, control plane and backfill) and `tsquery` (`to_tsquery('simple', ...)` in `BigramArchiveSearch`) produce matching lexemes without PostgreSQL default-parser re-splitting (`mS/cm`, `W/(m·K)`, `a+b`, `2024-01-15`), while CJK bigram OR-rank retrieval and `pg_trgm` ILIKE mode (`_escape_like` keeps literal `a_b` matching) remain unchanged. `mcp_memory.raw_archive_canonical_scoped` continues to project indexed rows with verified `content_text`; gaps are restored by search backfill.

## Supersession of ADR-0009 and ADR-0015 principles and side-effect boundaries

Issue #180's architecture explicitly introduces two automatic pre-model behaviors that conflict with literal readings of earlier ADRs. Earlier ADRs did not authorize silent override; this section states exactly what is superseded and what is not.

### ADR-0009: "Agents decide when to retrieve them" (line 14)

- **What is superseded (narrowly):** the requirement that *every* retrieval of agent memory context must be initiated by an agent decision is superseded for exactly two automatic, read-only pre-model context injections:
  1. **Read-only memory-card L0 injection:** `PromptAssembler` injects all active + pinned memory cards (read-only, ordered by kind then key, with snapshot version/provenance and card refs) into the `<memory_l0>` block at the front of the system prompt without an agent tool call. Automatic retrieval applies to *reading* the pinned cards; only the agent creates or revises cards through `memory_write`.
  2. **Automatic pre-model compaction context selection:** when the deterministic budget trigger (or an explicit manual compaction command / reactive provider overflow retry) fires, the runtime selects the derived context projection + verbatim tail and exposes session-scoped archive retrieval routes automatically before the next model call, without an agent-issued archive retrieval call.
- **What is NOT superseded:**
  - Agents still decide when to call `memory_search`, `memory_read`, `memory_query` and scoped read-only SQL tools, and what query to issue.
  - Agents still decide when to write or revise memory cards (pinned or unpinned). The system never writes or rewrites agent-owned cards and never creates cards automatically; `memory.index.suggested` remains an ignorable hint only. Automatic card authoring remains rejected (ADR-0009's "the system does not automatically label every record important" stands).
  - The raw archive remains append-only and authoritative: raw records are never updated or deleted; automatic pinned-card L0 injection and projections are derived views with explicit provenance, never replacements for raw records.
  - Fail-closed archive persistence for `model.request`, `model.response` and tool side effects is unchanged: `AgentModelCall` still fails closed (`ArchiveUnavailable`) when a model request/response cannot be archived, and no compaction success or fallback can bypass that barrier.

### ADR-0015: "prompt building must stay a pure, side-effect-free projection of checkpoint state" (line 45, "Rejected approaches")

- **What is NOT superseded:** `ContextBudget.fit`, `ContextBudget.normalize_tool_outputs` and per-call prompt-copy construction remain pure functions of checkpoint messages — they never mutate stored `ToolMessage` objects, never rewrite checkpoint `messages`, and never reconstruct legacy truncated checkpoint content into checkpoint storage. Formatting a resolved model prompt from an already-resolved view stays side-effect-free.
- **What is superseded:** the blanket application of that purity rule to the entire pre-model assembly step (`PromptAssembler.assemble` -> `ContextCompactor.view_for`). The pre-model compaction assembly hook is an explicit orchestration step that performs bounded, auditable side effects before `ContextBudget` formats prompt copies.

### Exhaustive side-effect boundary of pre-model compaction assembly

`ContextCompactor.view_for` is allowed to cause **only** the following side effects, and no others:

1. **Derived projection storage writes (`runtime_checkpoint` schema, owned by `agent_runtime`):**
   - `save_candidate`: insert append-only `context_projection` and `context_projection_slot` rows (idempotent by deterministic `projection_id` + `content_hash`); existing rows and raw archive data are never mutated.
   - `activate`: move the per-thread `context_projection_active` pointer only after candidate persistence, content/hash/reference/watermark/token-limit validation and circuit persistence succeed (monotonic by covered range). If the subsequent `context.compacted` audit append fails, the pointer is conditionally rolled back (`restore_previous_active`) to the previous active projection (or removed when none existed).
2. **Circuit-breaker state persistence:** `load_circuit` / `save_circuit` on `context_compaction_circuit` (`record_success` on full success, `record_failure` only on real candidate build/persist/validation/activation/archive failures — never on untriggered no-op, circuit-open skip, non-advancing window, or oversized-tail safe fallback; `recovered()` when a watermark/input advance is observed after circuit open).
3. **Raw-archive reads and idempotent message-reference binding:** canonical sequence/content lookups and `trajectory.ensure_messages(state)` which binds checkpoint message identities to immutable archive record ids (appending only not-yet-bound user/tool/assistant input records through the normal archive recorder, never modifying prior records).
4. **Append-only compaction audit records via `ArchiveCapture`:**
   - `context.compacted`: appended at most once per successful projection activation, after `activate` and circuit save, with `duration_ms` measured over the complete synchronous compaction critical path (from `view_for` entry including active/circuit loads through candidate build, persistence, validation, activation and circuit persistence). These fields feed the `context.compacted` audit and Prometheus `sextans_compaction_duration_seconds` samples; acceptance p95 target remains <= 500 ms.
   - `context.compaction.failed`: appended (best-effort with logged warning if archive unavailable) whenever a triggered compaction fails to build a candidate (including empty covered window or unresolvable covered sequences), persist, validate (including unknown algorithm version or corrupted hash/content), activate, or archive `context.compacted`, carrying `reason_code`, `detail`, `fallback_view` and consecutive failure count.
5. **Provider overflow retry side effects (`AgentModelCall`, outside `view_for` but triggered by pre-model assembly outcome):** on a precisely identified provider context-window overflow, the failed attempt's drained observations are appended once as `model.interaction` and `model.error` is appended once, then the single forced retry runs through the same `PromptAssembler`/`view_for` path with its own `model.request` archive record. Normal non-overflow errors follow the unchanged single-attempt path.
6. **Operator-controlled migration/backfill side effects (outside `view_for`, no model call involved):** `PostgresProjectionMigrator` executes only the versioned DDL steps plus ledger inserts/deletes in `runtime_checkpoint`, each in its own advisory-locked transaction. Controlled backfill reads canonical archive records, builds deterministic candidates and (unless `dry_run=true`) inserts append-only projection/slot rows idempotently and optionally moves the active pointer; it never appends raw-archive records, never rewrites checkpoints or circuit state, and `dry_run=true` is write-free.

**Explicitly forbidden side effects (remain rejected / out of scope):** LLM-generated summaries or extra normal LLM calls for compaction, background precompute, mutating checkpoint `messages` in the checkpointer, updating/deleting raw archive rows, auto-writing memory cards, cross-session/cross-task context switching in the automatic path, and rendering tool skeletons into the injected prompt.

## Measurement basis

Measurements below were produced on 2026-12-28 by the prototype on branch `feature/auto-compact-prototype` under `prototypes/auto-compact/` (`REPORT.md`, `bench/`, `results/`). The branch also keeps fetched primary sources under `external/`; generated `data/*.jsonl` and `.venv/` are ignored and regenerated from fixed seeds by the commands in `REPORT.md` §9.2 (dev seeds `0..11`, test seeds `12..19`, retrieval sessions `1000..1179`, archive record md5 `a58275bd8265666404a498c0638c3f49`). The prototype branch is disposable; this ADR is the durable summary of its measurements. The worktree `feature/auto-compact-prototype` commit is recorded in `Measurement provenance` below.

Environment: local PostgreSQL 18.7 (Homebrew, aarch64-apple-darwin27.2.0), database `auto_compact_bench`, extensions `pg_trgm 1.6` and `vector 1.0.0`. Corpus is synthetic: 20 sessions (12 dev + 8 test), 228 golden substring probes, 8,952 archive records (~40M characters), ~234 MB loaded and ~281 MB with all indexes. Summarizer in B/C is a deterministic scripted stand-in (including a lossy variant and 15% fault injection), not a real LLM; embedding for pgvector is a 512-dimension hashing substitute, not bge-m3. Latency for summaries samples a fixed distribution (median ~2.6 s; not scaled by input token count). Prices are illustrative: input $3/M, cache read $0.30/M, cache write $3.75/M, output $15/M. Recall is deterministic substring-probe scoring, not LLM judging and not end-to-end task success.

Not measured: production `raw_archive_record`/MinIO content, a real LLM summarizer, LLM-as-judge or human blind review, real bge-m3, `zhparser`/`pg_bigm`/`pgroonga`, retrieval fusion and reranking, a full agent search→read→continue loop, production concurrency/hardware, cross-session migration, and production integration tests.

## Main experiment (20 sessions, 228 probes)

| Configuration | Total recall | Constraint | Buried evidence | Recoverable | Task readiness (context/recoverable) | Input tok/call | Cost/session (main/compaction) | Compactions/session | Compaction latency p50/p95 | Provider compaction input tokens |
| --- | ---: | ---: | ---: | ---: | --- | ---: | --- | ---: | --- | ---: |
| baseline `ContextBudget.fit` | 0.183 ± 0.161 | 0.251 | 0.000 | 0.534 | 0.225 / 0.573 | 18,492 | 1.342 / 0 | 0 (39.4 trims) | — | 0 |
| **A_sync** | **0.995 ± 0.020** | **1.000** | **0.983** | **1.000** | **0.996 / 1.000** | 13,334 | **1.004 / 0** | 8.95 | **24.2 / 51.7 ms** | **0** |
| A_bg | 0.995 ± 0.020 | 1.000 | 0.983 | 1.000 | 0.996 / 1.000 | 13,019 | 1.045 / 0 | 11.60 | 20.8 / 49.2 ms | 0 |
| B_sync | 0.921 ± 0.039 | 0.899 | 0.983 | 0.925 | 0.945 / 0.949 | 12,412 | 0.961 / 3.391 | 8.35 | 2,533 / 5,657 ms | 21,657,851 |
| B_bg | 0.921 ± 0.039 | 0.899 | 0.983 | 0.925 | 0.945 / 0.949 | 12,242 | 0.970 / 5.463 | 9.00 | 2,194 / 5,381 ms | 34,852,165 (waste 11,545,103) |
| C_sync | 0.662 ± 0.034 | 0.899 | 0.000 | 0.838 | 0.699 / 0.866 | 12,418 | 0.965 / 0.777 | 8.60 | 2,471 / 5,004 ms | 4,561,432 |
| C_bg | 0.662 ± 0.034 | 0.899 | 0.000 | 0.838 | 0.699 / 0.866 | 12,332 | 0.986 / 0.967 | 11.05 | 1,852 / 4,647 ms | 5,534,079 (waste 954,918) |
| B_lossy_sync | 0.847 ± 0.062 | 0.875 | 0.767 | 0.895 | 0.879 / 0.923 | 12,362 | 0.957 / 3.342 | 8.25 | 2,556 / 5,581 ms | 21,452,547 |
| C_lossy_sync | 0.640 ± 0.049 | 0.869 | 0.000 | 0.828 | 0.676 / 0.860 | 12,411 | 0.965 / 0.771 | 8.55 | 2,514 / 4,594 ms | 4,550,911 |

Split generalization (dev 12 / test 8): A_sync recall 1.000 / 0.989, baseline 0.112 / 0.291, B_sync 0.927 / 0.911, C_sync 0.666 / 0.655. All normal-path failed/rolled-back/overflow counts were 0.

Threshold/tail holdout (dev+test): `A_sync_t70_tail20` recall 0.995 (dev 1.000 / test 0.989), input 12,274 tok/call vs 13,334 (-8.0%), cost 0.968 vs 1.004, 9.85 compaction events/session vs 8.95. This supports the 0.70/0.20 defaults; more aggressive thresholds trade more frequent compaction for smaller context.

### A component ablation (dev 12 sessions)

| Configuration | Total recall | Constraint | Buried | Recoverable | Task readiness (context/recoverable) | Input tok/call | Cost/session |
| --- | ---: | ---: | ---: | ---: | --- | ---: | ---: |
| A_sync full | 1.000 | 1.000 | 1.000 | 1.000 | 1.000 / 1.000 | 13,400 | 1.031 |
| A_no_ledger | 0.840 | 0.784 | 1.000 | 0.936 | 0.850 / 0.915 | 13,072 | 1.014 |
| A_no_head | 0.927 | 0.902 | 1.000 | 0.927 | 0.951 / 0.951 | 13,253 | 1.023 |
| A_no_evidence | 0.739 | 1.000 | 0.000 | 0.891 | 0.750 / 0.896 | 13,111 | 1.017 |
| A_no_skeleton | 1.000 | 1.000 | 1.000 | 1.000 | 1.000 / 1.000 | 12,553 | 0.989 |
| A_no_head_no_ledger | 0.400 | 0.189 | 1.000 | 0.604 | 0.435 / 0.649 | 12,892 | 1.009 |
| C_no_prune_layer (= B on dev) | 0.927 | 0.902 | 1.000 | 0.927 | 0.951 / 0.951 | 12,528 | 4.444 |

The constraint ledger, head opening and evidence excerpts are the load-bearing projection components; the tool skeleton has no probe recall effect (though its behavioral/audit value is not measured by these probes).

### Fault injection (15% of compactions, dev+test)

| Configuration | Final recall | Constraint / buried | Recoverable | Compactions | Failed | Rolled back | Fallbacks | Overflow | Lowest post-compaction recall (mean) | Cost/session |
| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| B_sync_fault15 | 0.921 | 0.899 / 0.983 | 0.925 | 209 | 66 | 66 | 66 | 0 | 0.290 | 3.919 |
| C_sync_fault15 | 0.779 | 0.934 / 0.350 | 0.902 | 174 | 19 | 19 | 51 | 0 | 0.630 | 1.501 |
| C_bg_fault15 | 0.728 | 0.921 / 0.200 | 0.875 | 229 | 14 | 14 | 38 | 0 | 0.617 | 1.744 |

Zero overflow depends on rolling back to the last usable view; the intermediate recall dip under B failures (0.290) is a reason to gate view switching on persisted, validated projections.

### Background precompute sensitivity (dev 12 sessions)

| Configuration | Summary latency median | Compaction events | Adopted / discarded | Recall | Input tok/call | Cost/session | Provider input tokens | Wasted tokens | Compaction p50/p95 ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| C_bg | 1.0 s | 136 | 52 / 10 | 0.666 | 12,220 | 1.909 | 3,073,474 | 104,412 | 1,200 / 1,659 |
| C_bg | 2.6 s | 136 | 41 / 54 | 0.666 | 12,517 | 2.045 | 3,525,217 | 730,939 | 1,719 / 4,016 |
| C_bg | 5.0 s | 137 | 39 / 59 | 0.666 | 12,602 | 2.069 | 3,594,567 | 800,952 | 3,289 / 7,705 |
| C_bg | 8.0 s | 135 | 36 / 61 | 0.666 | 12,574 | 2.065 | 3,594,275 | 813,753 | 5,339 / 8,000 |
| B_bg | 1.0 s | 126 | 43 / 11 | 0.927 | 12,249 | 5.611 | 17,567,363 | 1,788,106 | 1,200 / 1,593 |
| B_bg | 5.0 s | 104 | 2 / 84 | 0.927 | 12,426 | 7.346 | 24,320,850 | 10,825,055 | 4,681 / 8,000 |

Strict `history_version` checks make candidates stale as soon as another message is appended; in this workload background precompute adds no recall and costs more.

### Postgres retrieval experiment (8,952 records, 228 probes)

Index build cost: `archive_session_seq_btree` 0.016 s / 0.4 MiB; `pg_trgm_gin` 3.561 s / 11.0 MiB; `bigram_tsvector_gin` 0.498 s / 7.2 MiB; `jieba_tsvector_gin` 0.261 s / 4.1 MiB; `raw_unsplit_tsvector_gin` 0.118 s / 2.4 MiB; `pgvector_hnsw_512` 2.401 s / 21.1 MiB.

| Retrieval method | scoped_canonical hit@5 (constraint / buried; lexical / paraphrase) | scoped_canonical p50 / p95 | scoped_all hit@5 / snippet hit@5 | global subset hit@5 / p50 / p95 |
| --- | --- | ---: | ---: | ---: |
| bigram tsvector GIN | 0.412 (0.321 / 0.667; 0.511 / 0.253) | 2.03 / 3.56 ms | 0.504 / 0.215 | 0.346 / 45.8 / 90.7 ms |
| jieba tsvector GIN | 0.263 (0.250 / 0.300; 0.284 / 0.230) | 2.23 / 4.20 ms | 0.373 / 0.092 | 0.192 / 50.2 / 128.9 ms |
| raw unsplit tsvector GIN | 0.000 | 0.06 / 0.11 ms | 0.000 | 0.000 / 0.08 / 0.15 ms |
| pg_trgm GIN | 0.618 (0.631 / 0.583; 0.879 / 0.195) | 84.2 / 437.9 ms | 0.706 / 0.219 | 0.269 / 333.6 / 656.7 ms |
| pgvector HNSW (hashed 512d) | 0.596 (0.804 / 0.017; 0.624 / 0.552) | 0.52 / 4.54 ms | 0.610 / 0.588 | 0.038 / 1.74 / 10.8 ms |
| memory summary ILIKE (refs only) | 0.057 | 0.064 / 0.121 ms | — | — |
| read-by-id / read-window (2000 chars) | p50 0.017 / 0.021 ms; p95 0.039 / 0.052 ms | | | |

`scoped_canonical` = same session and excluding `model.request`; the global subset (26 probes) is small and low-confidence. Raw `to_tsvector('simple', Chinese)` turns a run of Chinese characters into one token and scores 0; `model.request` snapshots duplicate answers and pollute top-5 snippets (snippet hit 0.215-0.219 for scoped_all); HNSW defaults lose recall (40-record sample: 0.075 vs 0.150 exact scan) and the hashing embedder is not bge-m3.

## Considered Options

- Keeping the current `ContextBudget.fit` projection trimming: rejected as the auto-compact path; it dropped oldest blocks 788 times across 20 sessions and retained 0.183 of probes (0.251 constraints, 0 chance for buried evidence).
- LLM structured summary as the default path (B, mainstream Claude Code/Codex style): rejected for v1; even the high-fidelity scripted summarizer lost constraints (0.899) and cost $4.352/session with 2.5 s p50 latency, and the real-LLM quality/price curve is unmeasured.
- Prune old tool results before summarizing (C): rejected; the buried-evidence recall was 0.000 because evidence was removed before reaching the summarizer (restoring the prune layer recovers dev recall to 0.927, equal to B).
- Background precompute (C): rejected for v1; stale candidates and wasted tokens dominate unless summarization is much faster and history changes less.
- Raw `tsvector('simple')` for Chinese: rejected; zero recall. `pg_trgm` alone: not the default because p50 84 ms / p95 438 ms on scoped canonical queries; retained as an optional high-recall lexical mode. `pgvector`: deferred pending measurement with bge-m3 and tuned HNSW.
- Relying on `memory_index` restricted SQL as the memory retrieval route: rejected; ILIKE hit@5 was 0.057, and it requires the agent to have created an index beforehand.

## Consequences

- Long research tasks stop silently losing old constraints and evidence in the prompt; the baseline's oldest-first trimming becomes a fallback only when a projection cannot be built or validated.
- Every compaction is auditable: projection rows, covered archive range and `context.compacted` records allow replay and re-derivation while checkpoints remain the recovery truth.
- The model gains an explicit recovery route from the compacted context into the canonical archive; retrieval latency and scope (session filter, excluding `model.request`) are part of the design, not an afterthought.
- Before any production rollout: replay with real anonymized `raw_archive_record` data, measure with the real summarizer and bge-m3 if vector search is considered, confirm concurrent Postgres performance, and add acceptance tests for constraint/evidence recall after compaction, tool-call pairing across the watermark, resume/wake during compaction, rollback on failure, and zero overflow under the configured trigger.
- Product choices settled here: auto-inject the read-only active + pinned memory cards (L0); 0.70/0.20 defaults; synchronous p95 target 500 ms with no added provider tokens; manual compaction included; tool-call skeleton kept only as audit metadata; cross-task transfer and model-initiated window switching out of scope for v1.

## Measurement provenance

- Prototype branch: `feature/auto-compact-prototype` (throwaway local branch; prototype path `prototypes/auto-compact/`), base commit `8bba77b` plus its prototype commit. `REPORT.md` and `bench/` contain reproduction commands; `results/` contains raw JSON outputs (`simulations.json`, `analysis.json`, `retrieval_results.json`, `faults.json`, `ablations.json`, `tuning.json`, `background_sensitivity.json`, `holdout_extra.json`, `explain_analyze.txt`, `explain_scoped.txt`).
- Seeds: dev `0..11`, test `12..19`, retrieval sessions `1000..1179`; latency seed `session_seed*7919+13`; fault hash `sha256(seed:seq:fault)`.
- Prototype commit: `b93d55c`.
