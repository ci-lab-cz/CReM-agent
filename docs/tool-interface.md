# Typed tool interface

Every authoritative mutation goes through this allowlist. There is no unrestricted SQL
write path for the agent.

## Calling convention

```bash
crem-agent call --run abc123 inspect_crem_db --json '{}'
crem-agent call --local-dev --db experiment.agent.db query_seed_fragments \
  --json '{"limit":20,"offset":0}'
```

`call` accepts its JSON object through `--json`, from a regular UTF-8 file with
`--json-file PATH`, or from stdin when `--json` is omitted or `--json-file -` is used.
`--json` and `--json-file` are mutually exclusive, and payloads are limited to 1 MiB.
Prefer file or stdin input for multiline, long, or quote-sensitive payloads.

Every response is a compact JSON object with either `ok: true` or a structured error.
Expected argument/JSON validation, database, filesystem, and RPC transport failures use
`{"ok": false, "error": "<stable category>", "message": "<safe detail>"}`. Unexpected
programming defects are not converted by the CLI and remain visible during development.

The generated `tool-manifest.json` in the agent workspace carries each tool's exact
required and optional fields plus operational notes. Unknown fields are rejected.
Its `phases.SEEDING` block gives compact schemas and example JSON payloads for seed
query, selection, and docking; example IDs must be replaced with returned query IDs.
Missing/unknown parameter errors report the required and optional fields without
repairing or executing the rejected action.

## Tools by area

- **run/state**: `inspect_run_state`, `resume_run`, `start_iteration`, `finish_iteration`,
  `stop_run`, `summary`
- **seeds/CReM**: `query_seed_fragments`, `select_crem_seeds`, `inspect_crem_db`,
  `inspect_atoms`, `query_compatible_fragments`, `inspect_fragment`,
  `apply_crem_operation`, `apply_multistep_path`
- **candidates**: `get_candidate_properties`, `filter_candidates`,
  `deduplicate_candidates`, `record_hypothesis`, `record_rejection`,
  `reject_candidate_token`, `record_shortlist`, `submit_for_docking`
- **docking/results**: `dock_seeds`, `dock_pending`, `get_docking_results`,
  `list_best_molecules`, `inspect_molecule`, `inspect_pose`, `get_pose_atoms`,
  `get_budget_status`, `get_top100_status`
- **optional analysis**: `inspect_target`, `analyze_interactions`,
  `get_interaction_details`, `record_custom_analysis`
- **session continuity**: `record_open_iteration_checkpoint` persists a bounded
  continuation for an iteration that is still open, when the runner asks for one because
  a context or request threshold was reached. The retiring session keeps its authority
  until the checkpoint is stored. `get_current_handoff` returns the newest continuation
  of either kind and reports its `kind`.
  `list_ready_candidates(iteration, limit=10, cursor=null)` retrieves existing READY
  candidate proof tokens from authoritative SQLite for that open iteration. It returns
  `candidate_token`, `candidate_smiles`, `primary_parent_mol_id`, `status`, and
  `created_at`, with `has_more`/`next_cursor` pagination. Limits are 1–20 rows and
  16 KiB canonical JSON per response; order is token order, not scientific ranking.
  It does not generate, submit, consume tokens, or expose session credentials. Use it
  after recovery instead of searching transcripts for redacted candidate identifiers.
- **environment audit**: `record_service_environment_snapshot` records the pinned
  deterministic service; the compatibility alias `record_environment_snapshot` has the
  same service-only meaning. `record_analysis_environment` records agent-submitted
  package and provenance data for the writable analysis environment.

`record_agent_state` remains accepted as a compatibility alias of `finish_iteration`, but
is deliberately absent from the generated manifest so that only one tool is offered for
finalizing an iteration.

`retire_provider_session` is runner-managed and never advertised to the model: only the
runner may end a session's mutation authority. Normal retirement requires its checkpoint
to be stored. If even the checkpoint request exceeds the hard input cap, the runner may
use `HARD_CONTEXT_CAPACITY`; the service first creates an audited recovery checkpoint
that marks incomplete conversation state, records the observed, projected and threshold
token counts plus the provider-request count, then retires the session.

`import_artifact` and `export_readonly_snapshot` are RPC-boundary operations owned by the
service process. They appear in the manifest only for socket-based runs, and
`export_readonly_snapshot` is additionally disabled under Bubblewrap, where the read-only
snapshot is already mounted. Same-user `--local-dev` calls dispatch straight into the
library and cannot reach either one.

Dependency provenance is sanitized before output or persistence: URL user information,
queries and fragments, credential fields, and identifying local paths are removed, while
package versions, remote repository paths, requested revisions, and commit IDs are
retained.

## Seed selection

`select_crem_seeds` inserts the complete requested seed batch atomically. A selection must
include integer `fragment_id` and `membership_row_id` values from a radius-3
`query_seed_fragments` result, plus a non-empty string `rationale`. The service assigns
exactly one reproducible random stereoisomer when a selected or user-supplied seed has
unassigned stereochemistry.

`inspect_run_state` reports `seeds`, `required_seeds`, and `missing_seeds`, so autonomous
clients can size the required batch without a probing mutation.

## CReM size parameters

Use operation-specific fields inside `parameters` for queries and generation:

| Operation | Fields | Existing defaults | Meaning |
|---|---|---|---|
| `grow` | `min_atoms`, `max_atoms` | 1, 2 | Added fragment atoms |
| `link` | `min_atoms`, `max_atoms` | 1, 2 | Linker atoms |
| `make_cycle` | `min_atoms`, `max_atoms` | 1, 10 | Linker atoms |
| `mutate` | `min_size`, `max_size` | 0, 10 | Removed fragment atoms |
| `mutate` | `min_inc`, `max_inc` | -2, 2 | Net atom-count change |

For example, `"parameters": {"min_atoms": 1, "max_atoms": 6, "min_freq": 1}`
requests grow fragments within an explicitly chosen size range. This is syntax guidance,
not a recommended search range; the agent chooses scientifically justified bounds.
Omitting fields preserves the defaults above. `grow` rejects the four mutate size fields
with `ConfigurationError` before launching a query worker; it never silently renames them.
The same validation applies to direct generation and multistep requests. Valid
database-property filters remain supported. `radius` controls the chemical environment
used for compatibility matching and does not specify fragment size.

## From a compatible fragment to docking

The manifest's `tools.apply_multistep_path.step_fields` lists exact required and optional
step fields/types from the validator. `phases.GENERATION` gives typed JSON examples for:

1. `apply_crem_operation`: enumerate products using the exact parent SMILES and query
   operation, radius, sites, fragment row and parameters.
2. `apply_multistep_path`: use the authoritative `primary_parent_id` and selected step(s)
   to obtain a candidate token. Each step uses the current parent's SMILES implicitly;
   do not include `smiles` inside a step. `product_index` is zero-based within the returned
   page; match `product_offset` to enumeration `offset` and retain its `max_products`.
3. `submit_for_docking`: submit the returned READY, eligible token with the same open
   iteration, an appropriate recorded hypothesis, rationale and expected effect.
4. `dock_pending`: dock after submitting the scientifically justified intended batch.

Replace all illustrative IDs, sites, operation/parameter choices, indices and event keys
with actual run values. A maximum batch size is not a quota. Keep scientific choices with
the agent; reuse existing tokens/work and reuse an event key only for an identical retry.
For persisted `link` steps, put the partner's `second_source_id` in root `source_mol_ids`;
agent-provided `second_smiles` cannot replace authoritative source provenance.

## Interaction analysis

`analyze_interactions` calculates ProLIF once and returns a compact summary with exact
interaction-type counts and the number of distinct interacting residues. Complete mapped
interaction occurrences are retained in a compressed, integrity-checked run artifact
rather than returned in provider context.

`get_interaction_details` reads that artifact without recalculation and provides bounded
pages either by residue (stable alphabetical grouping, not a scientific ranking), as full
occurrences, or as the relevant ligand/protein atom tables. Residue and interaction
filters apply to the interaction views.

An identical request reuses the existing analysis only when the stored pose, raw pose
mapping data, receptor contents, interaction selection, and ProLIF/RDKit runtime versions
all match.

The complete evidence is atomically published under service-owned run storage as
`artifacts/analyses/prolif/<analysis-id>.json.gz`. It includes the exact SMILES, pose and
mapping hashes, sanitized package provenance, complete pose-to-CReM correspondence,
relevant ligand/protein atom descriptors, and every occurrence with all native ProLIF
metadata fields converted to JSON-safe representations. Tool responses expose only its
opaque ID, hashes, sizes, and paginated contents — never its service-side filesystem path.

## Direct library imports

Direct `AgentService`, `RunRepository`, and `CReMDatabase` imports are for same-user
development and tests only. A production search agent receives neither repository access
nor an authoritative DB path and must use the socket tools.
