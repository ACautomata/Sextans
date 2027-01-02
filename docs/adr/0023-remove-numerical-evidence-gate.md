# Remove the numerical run-id evidence gate

---
status: accepted
supersedes: ADR-0017 only for the numerical run-log verification gate, `validate_experiment_planning_report`, `get_validation_report` and team-task completion evidence ids
related: ADR-0020
---

ADR-0017 made the experiment planning report depend on verifying cited numerical runs against
the formal `solve_model` records in `session.tool_call`: a planning run-log repository backed by
the `mcp_planning_read` role, a planning verification policy and
`validate_experiment_planning_report` tool, a runtime numerical evidence review rule
(`NumericalPlanReferenceRule`), a team-task completion gate requiring a computation or
validated report id (`NumericalTeamTaskCompletionRule`), and a control-plane
authoritative-validation path that called planning's `get_validation_report`. The user decided
that this whole cross-service evidence-id verification mode is not wanted.

## Decision

- **Experiment planning reports are ordinary artifacts.** `submit_experiment_planning_report`
  only performs structural/contract pre-checks (`ArtifactPayloadRules` plus finite-number
  checks), persists the submission/publication records and returns the artifact card;
  `search_experiment_planning_reports` stays read-only over planning's own database. Planning
  keeps no run-log repository and reads no other service's tables.
- **Contracts carry report content only.** `ExperimentPlanningReportPayload` drops `run_refs`;
  `QuotedMetric` drops `run_id` and `tool_call_id` (keeping name, metric key, value and unit);
  `RunReference` is removed; `goal`, `model_rationale`, `parameters`, `quoted_metrics`,
  `objective_constraints`, `sections` and `exploratory_notes` remain as report body.
- **Runtime rules and evidence loaders are removed.** `NumericalPlanReferenceRule`,
  `NumericalTeamTaskCompletionRule` and the solve-record/team-task evidence loaders that existed
  only for them are deleted; `solve_model` async wait/notification and `pending_waits` are
  unchanged.
- **Control plane stops validating this artifact domain.** `experiment_planning_report` no
  longer runs `AuthoritativeArtifactValidation` and no longer calls planning's
  `get_validation_report`; runtime forwards its artifact cards like any other artifact.
  Authoritative validation for `molecule_candidates` and `formulation_candidates` is unchanged.
- **Planning database boundary.** With the run-log reader gone, `mcp_planning_read` and its
  `session.tool_call` grant are deleted (ADR-0020); planning owns only
  `sextans_mcp_planning`.
- **No data migration.** The product has not launched; old planning reports and artifacts are
  discarded and rebuilt.

## Considered Options

- **Keep the verification gate as an optional warning:** rejected; the user removed the mode
  entirely and the report is an ordinary authored deliverable.
- **Keep run references as documentation without checking them:** rejected; the run-id fields
  are what forced cross-service coupling and the four-layer gate.
- **Keep `mcp_planning_read` for auditing:** rejected; an audit requirement is not a runtime
  reader and cross-service database access is not the audit mechanism.

## Consequences

- ADR-0017 stays as a historical record of the removed gate; its solver/job architecture and
  srun/sbatch behavior remain accepted.
- Experiment planning reports, web cards, docx/PDF export and skills describe report body
  content only; no run refs, validation report or evidence ids.
- Other artifact domains keep their authoritative validation and validation reports.
