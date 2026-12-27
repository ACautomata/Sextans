# Retain complete tool results in checkpoints and truncate only prompt copies

---
status: accepted
extends: ADR-0003, ADR-0009
---

Tool results enter conversation checkpoints in their complete serialized form while they fit the configured retention caps; the model prompt receives a per-call truncated copy built from the stored message, and prompt construction never modifies the stored message. A later LLM call with a larger budget can therefore reuse more of the same result, while checkpoints stay bounded and the raw archive remains the authoritative complete record (ADR-0009).

## Decision

- Write-time truncation is removed. `ToolMessageBuilder` (synchronous tools, skill tools, denials) and `RunOrchestrator` (asynchronous operation completions) store the complete serialized result, including `mcp_declarations`, through `ToolResultRetention.stored_content`. The archive still records the complete `output` and the untruncated raw `message` before the checkpoint message is built.
- `ContextBudget.fit` and `ContextBudget.truncate_tool_output` only build prompt copies. Tool messages longer than `TOOL_OUTPUT_MAX_CHARS` (default 12000) are copied into a JSON preview envelope (`ok`, `truncated`, `tool`, `original_chars`, pinned `mcp_declarations`, `preview`); token-budget trimming copies messages as well. The checkpoint messages are never mutated in place.
- Checkpoint storage is bounded by two caps: `TOOL_RESULT_CHECKPOINT_MAX_CHARS` (default 64000, one result) and `TOOL_RESULT_SESSION_MAX_CHARS` (default 256000, the sum of tool message content chars currently retained in the session checkpoint; it must not be smaller than the single-result cap).
  - Within both caps the stored message is the complete serialized result.
  - Over the single-result cap, the stored message is a preview envelope bounded by 64000 chars with `reason: "checkpoint_result_limit"`.
  - Over the session cap, the remaining session budget bounds the envelope (`reason: "checkpoint_session_limit"`); once the session budget is exhausted the envelope keeps only its metadata and an empty `preview`.
  - Envelopes carry the archive `raw_record_id` when the runtime already knows it (synchronous tools, skill tools and recovered terminal results).
- Legacy boundary: checkpoints written before this policy already contain truncated envelopes without the complete text. They stay truncated when a larger budget builds a prompt; the runtime never reconstructs them from the archive. The complete output of those older calls is still in the raw archive `tool.result` record and is readable through the authorized raw-record API (`/api/sessions/{session_id}/raw-records/{record_id}` and its `/raw` content). This change does not promise recovery of previously truncated content.
- SSE replay and query records: `TOOL_CALL_COMPLETED` and the control-plane tool-call/query record keep the complete output for the authorized session participants, including validation reports and evidence cards rendered in the workbench. Redis replay streams are bounded by `EVENT_STREAM_MAXLEN` (default 1000) and `EVENT_STREAM_TTL_SECONDS` (default 3600). Full audit reads of older records go through the permission-checked raw-record API. The model prompt never receives more than the per-call preview; the prompt does not expose complete raw records.

## Size measurements

Representative payloads measured with the default prompt budget (`CONTEXT_MAX_TOKENS=24000`, `TOOL_OUTPUT_MAX_CHARS=12000`) and default retention caps. `state JSON` is the serialized JSON size of the conversation messages (human + tool call + tool result + final reply), a proxy for the per-checkpoint state blob copied on each checkpoint step.

| Payload | Full chars | Old checkpoint | New checkpoint | Prompt copy | Old state JSON | New state JSON |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `search_compounds` top 20 with properties and rationale | 5,288 | 5,288 | 5,288 | 5,288 | 8,564 | 8,564 |
| `knowledge_search` top 10 with excerpts and citations | 15,379 | 11,999 | 15,379 | 11,999 | 26,441 | 33,767 (+27.7%) |
| Raw record read of a 16k-char tool result | 16,279 | 11,999 | 16,279 | 11,999 | 36,247 | 49,253 (+35.9%) |
| Oversized `search_compounds` result (120,537 chars) | 120,537 | 11,983 | 63,928 | 11,989 | 32,679 | 171,384 (5.2×, single cap) |
| ~1 MB tool result (1,016,423 chars) | 1,016,423 | ≤12,000 | 63,929 | ≤12,000 | — | bounded by single cap |
| 25 sequential 16,044-char raw-record reads | 401,100 | ~300,000 (25 × 12k) | 257,232 (15 complete + 10 envelopes) | ≤12,000 each | — | ~781 KB |

The default caps follow from these measurements:

- Single result 64,000 chars is about 5.3× the default prompt preview and covers the representative 15k–16k-char literature and raw-record outputs completely, while keeping any one result usable by a larger-budget prompt (for example the 128k-window input budget of 96,000 tokens). A ~1 MB result is still bounded to ~64k chars in the checkpoint.
- Session 256,000 chars holds about four maximum-size results or fifteen 16k-char results and limits the measured checkpoint state to roughly 0.8 MB. Because LangGraph writes a full state copy per checkpoint step, an unbounded session would multiply that growth by every later step; deployments that need more reuse can raise the environment values explicitly.

## Considered Options

- Keeping write-time truncation in the checkpoint: rejected because raising the budget or rebuilding a prompt can never recover content already discarded from the conversation state.
- Storing complete tool results without caps: rejected because each LangGraph checkpoint step copies the whole message list; a long research task would grow storage and replay cost without bound.
- Truncating SSE output or query records to the prompt preview: rejected because the workbench query records render validation reports, evidence and result tables from the complete output, and authorized raw-record reads are the documented audit path. Replay retention is already bounded by Redis stream limits.
- Reconstructing legacy truncated messages from the raw archive during prompt construction: rejected because prompt building must stay a pure, side-effect-free projection of checkpoint state; recovery goes through the explicit authorized raw-record tools.

## Consequences

- Tool-call pairing, token budget, handoff drafting and message replay still operate on the same message objects; prompt construction only substitutes copies, so replay from a checkpoint is deterministic.
- The checkpoint stores complete tool results only up to the session cap; later large results fall back to preview envelopes and agents must read the raw archive when they need the full text again.
- Operators can tune `TOOL_RESULT_CHECKPOINT_MAX_CHARS`, `TOOL_RESULT_SESSION_MAX_CHARS` and `TOOL_OUTPUT_MAX_CHARS` without code changes; invalid combinations fail fast at settings construction.
