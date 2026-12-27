# Shared artifact payload contracts for MCP producers and the confirmation gate

---
status: accepted
extends: ADR-0002, ADR-0007, ADR-0011
---

Artifact payload numeric ranges used to live only in the control plane
(`ArtifactPayloadRules`), while MCP producers generated payloads under their own
contract models. A payload could pass the producer's schema and still be rejected by
the control plane when a user confirmed it ("can generate but cannot confirm").
ADR-0002 and ADR-0007 make `packages/contracts` the single source of truth for tool
schemas and `ArtifactCard`; the payload ranges belong there too (issue #100, PR #80
review item 15).

## Decision

- `packages/contracts` (`sextans.contracts.artifacts`) is the one authoritative
  definition of editable artifact payload numeric ranges:
  - range constants (`RATIO_MIN`/`RATIO_MAX`, `AMOUNT_MIN`, `STEP_ORDER_MIN`,
    `DURATION_MIN_FLOOR`, `CANDIDATE_RANK_MIN`, `TOP_K_MIN`/`TOP_K_MAX`);
  - contract payload models (`ExperimentStep`, `BillOfMaterialsItem`,
    `FormulationComponentInput`, `RankCriteria`, `RankedCandidate`, ...) bind those
    constants as field constraints, so exported JSON Schema snapshots encode the same
    bounds;
  - `ArtifactPayloadRules` validates raw payload dictionaries for every artifact type
    and reports structured `ArtifactPayloadViolation` entries (`artifact_type`, `path`,
    `rule`, `message`); `ArtifactPayloadError.details()` is the shared wire shape for
    MCP error details.
- Authoritative ranges by artifact type:

  | Artifact type | Field | Shared range |
  | --- | --- | --- |
  | `experiment_plan` | `steps[].order` | integer >= 1 |
  | `experiment_plan` | `steps[].duration_min` | integer >= 0 |
  | `experiment_plan` | `bill_of_materials[].ratio` | 0..1 |
  | `experiment_plan` | `bill_of_materials[].amount` | >= 0 |
  | `formulation_candidates` | `candidates[].components[].ratio` | 0..1 |
  | `molecule_candidates` | `candidates[].rank` | integer >= 1 |
  | `molecule_candidates` | `candidates[].score`, `properties.*`, `criteria.weights.*`, `criteria.ranges.*.{min,max}` | finite number |
  | `molecule_candidates` | `criteria.top_k` | integer 1..100 |
  | `evidence_list` | - | no numeric range |

- The control plane keeps `application.artifact.model.ArtifactPayloadRules` as a thin
  adapter over the shared rules: confirm, edit and export map violations to
  `InvalidArtifactInput` (`INVALID_INPUT`) instead of maintaining a second range table.
- MCP producers (`experiment-templates`, `formulation-rules`, `molecule-properties`)
  enforce the same shared rules before returning an artifact card. Out-of-range input
  returns an `MCPErrorEnvelope` with code `INVALID_INPUT`, the same first violation
  message as the control plane and structured `details.violations`; raw
  `ValidationError`s or tracebacks do not leak. Formulation component ratios validate
  through `ArtifactPayloadRules.component_ratio_violations`, rank criteria through
  `rank_criteria_violations`, and rendered cards through `validate`.
- Schema validation (request/response shapes and domain validation reports of
  ADR-0011) stays separate from these payload range rules. The shared rules are the
  common guard between them so that a card an MCP service can generate is also
  confirmable by the control plane.

## Compatibility and versioning

- `SCHEMA_VERSION` remains `"1"`: no field was renamed or removed and the business
  ranges were not changed. The change moved existing control-plane checks into the
  shared contracts and filled contract constraints implied by existing models
  (`BillOfMaterialsItem.ratio`/`amount`; `RankCriteria.top_k`, `RankedCandidate.rank`
  and finite numeric values) so producers obey the same bounds the control plane
  already applied to plans and formulations.
- Future range changes update the shared constants/rules first, regenerate
  `packages/contracts/schemas` with `make schemas`, and regenerate
  `packages/api-client` when the control-plane OpenAPI schema changes. Additive or
  tightening constraints that keep existing field shapes stay on schema version `1`;
  renames, removals or changed payload shapes require a new schema version and a
  compatibility note here.
- Historical non-compliant data is never rewritten or silently dropped:
  - existing control-plane artifact rows are returned unchanged by list/read;
    confirm/edit rejects them with `400 INVALID_INPUT` naming the first shared
    violation (for example `ratio must be <= 1`), while `reject` remains available;
  - experiment-plan export validates before rendering and rejects a non-compliant
    stored payload with `400 INVALID_INPUT` without writing an object;
  - MCP `get_validation_report` returns previously stored cards unchanged; only new
    generations reject out-of-range input with structured `INVALID_INPUT` details.
  - Remediation is explicit: a user edits the payload to compliant values or rejects
    the artifact; there is no automatic migration that rewrites historical records.
