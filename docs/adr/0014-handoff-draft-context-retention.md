# Handoff draft retains early constraints and reports information loss

---
status: superseded by ADR-0022 (historical stage handoff path removed)
extends: ADR-0004, ADR-0008
---

ADR-0004 makes a handoff document the only context a downstream session receives.
The draft is produced from the upstream session thread, and before issue #91 it fed
the whole history to the shared `ContextBudget.fit`, which trims oldest-first: in a
long session the early candidate criteria, constraints and user trade-offs could
fall out of the draft without the user noticing in the preview. ADR-0008 replaced
stage handoffs for new research tasks; this decision covers the historical stage
handoff compatibility path, which keeps the ADR-0004 boundary unchanged.

## Decision

- **Dedicated draft token budget.** The draft call gets its own input budget,
  `HANDOFF_DRAFT_MAX_TOKENS`, independent from the chat input budget
  `CONTEXT_MAX_TOKENS`. Unset, it defaults to
  `CONTEXT_WINDOW_TOKENS - LLM_MAX_OUTPUT_TOKENS` (the widest valid input for the
  configured window: 24000 at the default 32k window / 8k output reserve), so
  lowering `CONTEXT_MAX_TOKENS` to control chat cost does not shrink the draft
  budget. It must satisfy
  `HANDOFF_DRAFT_MAX_TOKENS + LLM_MAX_OUTPUT_TOKENS <= CONTEXT_WINDOW_TOKENS`
  and be a positive integer; invalid configuration fails fast at `Settings`
  construction with `ContextBudgetConfigError`. The draft can never widen past
  the model window and output reservation.
- **Head, digest, tail selection instead of oldest-first trimming.**
  `HandoffDraftContextBuilder` keeps the conversation in ordered turns (an
  assistant tool call and its paired tool results stay together). When the whole
  conversation fits the draft budget it is sent unchanged. Otherwise the budget
  is split:
  - up to 35% for the **head** (earliest turns, where task constraints are
    usually stated); the first turn is kept truncated if it alone exceeds the
    head share;
  - 20% reserved for the **digest** of the omitted middle;
  - the remainder for the **tail** (newest turns); the newest turn is kept
    truncated if it alone exceeds the tail share.
  Oversized messages are truncated to their allocated share. If an assistant
  turn's tool-call metadata cannot fit, the turn falls back to its assistant
  text alone and its tool results are reported as dropped, so no orphan tool
  results are sent.
- **Deterministic extractive digest, not a rolling LLM summary.** The middle
  turns' user and assistant text is condensed into a clearly labelled,
  incomplete excerpt digest (one excerpt of at most 240 characters per message,
  skipping tool payloads). It runs inside the draft request without an extra
  LLM call, so it adds no latency, cannot hallucinate and is deterministic to
  audit. A rolling LLM summary and structured-conclusion extraction were
  considered and rejected for the draft path: they add an extra model call and
  non-determinism, while the structured payload is already the draft model's
  own typed output. The draft system prompt tells the model the conversation may
  be condensed or truncated and that it must only rely on the provided
  information, never claim to cover information it was not given.
- **Information-loss report through API and preview.** The draft context is
  accompanied by `HandoffDraftContextReport` (`total_messages`,
  `included_messages`, `summarized_messages`, `dropped_messages`,
  `truncated_messages`, `max_tokens`). Every non-system conversation message is
  classified once: included verbatim, summarized as an excerpt, or dropped, so
  `included + summarized + dropped == total`; `truncated_messages` counts
  included messages whose text was cut. The report carries counts and the
  applied budget only, never upstream message content. It travels on the
  runtime `HandoffDraft`, is persisted on the control-plane handoff document in
  the `context_report` JSON column, and is returned by the handoff API. The
  preview dialog shows the exact counts: when nothing was lost it states that
  all messages were included; when messages were summarized, dropped or
  truncated it names the counts and warns that the draft may not include all
  details; without a report (historical rows) it states that provenance is
  unknown and does not claim full coverage.
- **The ADR-0004 boundary is unchanged.** Confirmation, immutability and
  read-only upstream rules are untouched. Downstream sessions still receive only
  the confirmed handoff document fields and read-only referenced artifacts;
  `context_report` is metadata about how the draft was built (counts and budget
  only) and opens no channel back to upstream chat history.

## Information-loss boundary

- Dropped messages are represented by neither verbatim content nor digest.
- Summarized messages have only a short excerpt; nuance and tool payloads from
  the middle turns are not sent to the draft model.
- Truncated messages keep only their leading text within the allocated tokens,
  with the budget's truncation marker.
- Tool-result payloads can be dropped when a turn falls back to text-only
  assistant content; the count appears in `dropped_messages`.
- Historical handoff documents written before this change carry an empty
  `context_report`; the preview treats them as unknown provenance rather than
  lossless, and stored rows are never rewritten.
- The report describes the draft input, not the confirmed handoff document's
  completeness: the user edits and confirms the final document and remains
  responsible for checking it.

## Consequences

- Draft requests stay strictly bounded by `HANDOFF_DRAFT_MAX_TOKENS` (verified
  by tests summing the conservative estimator over the sent messages), and every
  truncation is visible to the user before confirmation.
- Additive contract change: `HandoffDraft` and `HandoffDocument` gain an optional
  `context_report` (default empty), the API schema gains `context_report`, and
  `SCHEMA_VERSION` stays `"1"`; `make schemas` and `make api-client` regenerate
  the snapshots.
