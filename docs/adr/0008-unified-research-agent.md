# One research-task agent coordinating an asynchronous teammate team

---
status: accepted
supersedes: ADR-0004 for new research tasks
---

A research task has one persistent main conversation and one main assistant identity instead of separate molecule, formulation and material sessions. Each user turn or external wakeup starts at most one main ReAct run; the assistant freely chooses and combines domain tools, while long-lived state and all asynchronous collaborators remain outside that loop. Molecule screening, formulation screening and material writing are research activities, not workflow states or session boundaries. This removes the artificial one-way handoff boundary without pretending that one reasoning loop can perform concurrent work by itself.

Teammates are necessary, temporary collaborators rather than replacements for the former three stages. The main assistant creates and reclaims them; they run asynchronously with independent contexts, coordinate through a shared task board, and exchange direct agent-to-agent messages. Teammates may create subtasks and communicate laterally, but only the main assistant creates teammates in the first version. A research task permits one serial main run and multiple teammate runs. User input, teammate messages and tool completions wake the main assistant through ADR-0009's event system; waiting for an event ends the current run rather than polling inside it.

Existing stage sessions, lineage and confirmed handoff documents remain immutable and read-only. The system stops creating new stage sessions and handoffs; it does not rewrite historical conversations into unified tasks. New research tasks use one conversation for all research activities, and artifacts retain their own types and provenance without acting as stage gates.

## Considered Options

- Keeping three independent stage conversations connected by handoffs: rejected because it prevents the assistant from freely revisiting earlier reasoning and forces users to move structured context through a one-way boundary.
- A single uninterrupted process or synchronous nested teammate calls: rejected because a permanent main loop cannot safely handle concurrent user input, background collaborators, cancellation and process recovery. Teammates instead have independent runs and communicate through events.
- Removing teammates to obtain a literally single model loop: rejected because isolated working contexts and parallel research are required. "One agent" means one user-facing coordinator, not one model invocation in the whole system.
- Migrating historical sessions into unified tasks: rejected because it would destroy the audit meaning of existing immutable handoffs and read-only upstream sessions.

## Consequences

- The main loop owns reasoning, tool selection, continuation, waiting and completion. Domain services, memory and collaboration are tools, not fixed graph stages.
- Only the main assistant addresses the user. Teammates inherit the initiating tenant, user, research-task and role scope, receive no broader permissions, and remain subject to the same tool review and human-confirmation rules.
- The task board belongs to the agent team: the main assistant owns orchestration, and teammates own and execute their assigned tasks. Humans observe the board and may cancel work or ask the main assistant to redirect it; they are not ordinary assignees and do not claim or advance agent tasks. Teammates update their own tasks and may create subtasks. Task-board updates use optimistic versions.
- Skills may suggest methods and tool subsets, but no fixed activity order. Capability whitelists, tenant isolation, data scope and human confirmation remain deterministic constraints.
- ADR-0004 continues to describe historical data only. ADR-0003's `Session.id = thread_id` rule applies to a unified research-task conversation; old stage sessions retain their existing thread identities.
- Functional acceptance covers free cross-activity tool composition, revision of an earlier plan, asynchronous teammate coordination through the board and direct messages, and preservation of review, cancellation and recovery behavior. It does not claim an intelligence improvement without a benchmark.
- Deterministic domain proposals and authoritative artifact publication follow ADR-0011; the agent loop and event transport never treat an MCP transport success or agent-supplied pass flag as domain validation.
