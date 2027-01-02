---
status: superseded by ADR-0008 for new research tasks and by ADR-0022 (legacy stage architecture removed)
---

# Handoff document as the sole context boundary between sessions

Sessions form a tree (maximum depth 3, one session per stage) that forks when a user explicitly triggers a handoff. A `HandoffDocument` — user instruction, downstream prompt, typed payload, artifact references and suggested capabilities — is the only context a downstream session receives: it cannot read upstream chat history, and it may read only the artifacts listed in `artifact_refs`, read-only. Handoffs are forward-only, confirmed documents are immutable, and the upstream session becomes read-only once handed off. This makes stage boundaries auditable, keeps downstream context small and deterministic, and lets the user review exactly what crosses the boundary before it does.

## Considered Options

- Carrying the full upstream conversation into the downstream session: rejected because context grows unboundedly, leaks upstream noise and breaks the stage boundary.
- Free-form prompt only, without typed payload or artifact references: rejected because downstream tools would have to re-derive structured inputs and could not trace provenance.

## Consequences

- The draft is produced by a dedicated runtime node that reads the current graph state and does not append to the conversation; the user edits the prompt and toggles payload items in a preview dialog before confirming.
- Confirmation commits the document, the downstream session and an outbox event in one transaction; the request carries an idempotency key so a retry returns the same session.
- If runtime initialization fails the downstream session is marked `initializing_failed` and can be retried without losing the handoff document.


## Supersession for new research tasks

ADR-0008 replaces stage sessions and forward-only handoffs with one research-task conversation and a main assistant coordinating asynchronous teammates. Existing stage sessions, lineage and confirmed handoff documents remain immutable and read-only under the rules above; no new handoffs are created. ADR-0009 supplies the event and memory infrastructure for the unified conversation.

## Draft context policy

Issue #91 (ADR-0014): the historical stage handoff draft uses a dedicated
`HANDOFF_DRAFT_MAX_TOKENS` input budget, keeps the earliest and newest turns and
condenses omitted middle turns into a labelled excerpt digest, and reports
included/summarized/dropped/truncated message counts through the API and preview.
The confirmation, immutability and read-only upstream rules below are unchanged.
