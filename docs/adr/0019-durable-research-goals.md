# Durable goals within a research task

---
status: accepted
extends: ADR-0008, ADR-0009, ADR-0011
---

A research task may have successive natural-language goals. Only one may be unfinished, including while waiting, blocked or paused. The server verifies tenant, task ownership, write access and explicit user intent. Neither tool results nor teammate messages can grant authority. Ordinary conversation remains available and preserves the goal. Revisions retain the original text, history and cumulative usage and take effect at the next safe boundary.

## Continuation and authority

The server persists state changes together with pending wakeups so work can survive disconnection and restart. A normal reply ends one run. If the goal is running and no other trigger is pending, the server schedules continuation without inventing a user message. It deduplicates deliveries, retains every input, prioritizes user messages and rechecks identity, revision and state before dispatch. Main runs remain serial under ADR-0008.

Only a matching result or approval clears its dependency. Waiting requires no model polling. If no viable path remains, the main assistant reports partial results, attempts and missing conditions without relaxing the outcome. A blocked goal requires the missing conditions and explicit user authorization to resume. Stopping generation also pauses goal work. Pause and cancellation halt dispatch and attempt to interrupt ongoing calls. Late results are archived and charged without restarting work. Resume rechecks dependencies. Completion and cancellation are final and preserve prior work.

Only the main assistant can report progress, blockage or completion. Completion accounts for each current requirement with evidence, limitations and a final summary. The server rejects stale revisions, invalid or out-of-scope evidence and unmet checks or approvals, returning reasons for correction. Qualitative claims may use textual evidence. No separate plan, reviewer or task board is required.

## Fixed instructions and changing data

On entering goal mode, the main assistant binds the built-in instructions from [issue #210](https://github.com/ACautomata/Sextans/issues/210) once per goal outside compactable history. They guide delegation, source tracking and handling recurring difficulties. No external fetch, skill registration or periodic scheduling is required. The same prefix survives tool calls, runs, automatic continuation and revisions. Stateless requests may transmit it again. Only loss of execution context requires reconstruction. Ordinary questions during waits, pauses or blockage omit the instructions. Resume reuses them and termination releases the binding.

Each call separately receives the original goal, effective revision, state and budget as read-only user-level data outside history and editable hot notes. Teammates receive this data alongside their own assignments, without the main assistant's fixed instructions. Existing permissions and approvals always apply.

## Resource limits

The server checks the optional cumulative token budget before dispatch and charges actual main and teammate usage once per call ID. Concurrent calls may overrun the balance. The workbench shows the overage. Exhaustion pauses work until the user adds budget and explicitly resumes.

Per-run limits, bounded retries and repetition safeguards apply even without a budget. By default, three consecutive runs without progress prompt a strategy change and two more pause work. These thresholds are configurable. Compare normalized actions, results, evidence, artifacts and supported conclusions. Repeated claims do not reset the count. Waiting and ordinary interruptions do not count. Exhausted retries pause work with an explanation.
