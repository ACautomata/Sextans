# Remove the legacy stage-session and handoff architecture

---
status: accepted
supersedes: ADR-0004, ADR-0014
related: ADR-0008
---

ADR-0008 replaced the three-stage session chain with one research-task conversation per task, but the historical stage path (stage sessions, handoff documents, handoff drafts, the handoff outbox relay and its Redis stream, and the read-only `/handoffs` / `/handoff-context` / `referenced-artifacts` APIs) remained alive in code, schema and deployment even though no new stage session or handoff is created. The product has not launched, so no historical data needs to be preserved and no compatibility layer is required. This decision removes that architecture from the control plane and rewrites the `session` schema as a clean baseline instead of keeping migrations whose only purpose was the retired model.

## Decision

- **Research task is the only session kind.** The `session` table keeps `kind` with the single value `research_task`, plus lineage (`parent_session_id`, `depth`) and its cyclic/tenant guard trigger. `stage`, `handoff_id` and `legacy_stage` are removed, and read-only derivation is based on session status rather than historical stage or confirmed handoff state.
- **Handoff infrastructure is deleted.** The handoff application module and repository, the six handoff HTTP routes and their request/response schemas, the `HANDOFF_*` audit actions and `handoff_payload` redaction key, the `handoff_document` and handoff-only `outbox_event` tables, the outbox relay Celery task, management command and container, and the `handoff:events` stream configuration are removed. Session-creation requests no longer accept `stage`, and session responses omit stage and handoff identifiers.
- **Clean session migration baseline.** `session_db` has a single initial migration that creates the current schema (tables, constraints, triggers and guard functions) from an empty database. Migrations that existed only for the stage/handoff model, its renames, data backfills and compatibility transitions are deleted; there is no drop or compatibility migration. Tests that replayed old migrations become baseline schema tests.
- **Demo data and fixtures contain no legacy sessions.** `seed_demo` creates only the demo tenant and accounts.
- **Documentation reflects removal only.** ADR-0004 and ADR-0014 remain as archives marked superseded; the glossary and README / deploy documentation drop historical-stage and historical-handoff entries.

## Consequences

- The control plane no longer serves or audits any stage-session or handoff behaviour, and no deployment runs an outbox relay for handoffs. Task-event delivery through `task_event_outbox` and the event consumer remains.
- Legacy test fixtures, handoff tests and old migration-replay tests are deleted or rewritten as research-task and baseline-schema tests.
- Any database created before this change is rebuilt from the baseline; no production data migration is written because no production deployment exists.
- Shared session lineage, message, artifact and research-task behaviour is unchanged.
