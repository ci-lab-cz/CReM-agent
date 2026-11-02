# Transformation and provenance export

Run this offline command against a run database or its consistent SQLite snapshot:

```bash
crem-agent export-transformations \
  --db /path/to/run.sqlite \
  --run-id campaign-replica-01 \
  --output /path/to/transformations.json.gz
```

The output is one self-contained JSON document; `.gz` selects gzip compression.
Existing files are never overwritten. This command performs read-only SQL, does not
initialize/resume the run, and does not calculate SAScore or other descriptors. It is
an offline export command, not an additional agent RPC. No schema migration is needed.

## Snapshot and identity

All molecule, action and seed-selection reads use one read-only SQLite transaction.
Concurrent writes cannot mix table versions. Scores and statuses are those recorded
at this snapshot, **not necessarily those known when an action started**. Active,
stopped and incomplete runs can be exported. All persisted molecule rows participate,
including seeds, failed/pending/not-docked molecules and invalid-score records.
Unsubmitted candidate tokens are not persisted molecule endpoints and are not included.

The top-level `format` is `crem-agent-transformations`, with `format_version: 2`,
`database_schema_version`, `snapshot_observed_at`, selected `run_metadata`, and
`molecule_count`. `run_id` is explicitly operator-supplied because it is not stored as
a run identifier in this schema. Use the same unique run ID for repeated exports.
Each molecule's `identity` is the composite `(run_id, mol_id, stereo_id)`.
Molecules sort by `(iteration, id, stereo_id)`; sources sort by recorded molecule ID.

References in the database generally contain `mol_id` alone. A reference resolves only
when exactly one molecule has that ID; multiple stereoisomers with the same ID are
reported as ambiguous, never selected arbitrarily. Current schemas enforce unique IDs;
this also handles older or inconsistent records. References include their resolution,
resolved identity when available, score/status and score validity.

## Molecule fields

| Field | Meaning |
| --- | --- |
| `identity`, `smi`, `iteration`, `parent_id` | Recorded identity, CReM SMILES, generation/introduction iteration and molecule parent reference |
| `origin`, `seed_introduction` | Initial/introduced/generated origin (or unknown seed timing) and full persistent introduction event |
| `docking_score`, `docking_status`, `score_validity` | Snapshot raw score/status; validity is `finite`, `missing`, or `nonfinite` |
| `invalid_score_value` | Text representation of a nonfinite recorded score; otherwise null |
| `action_id`, `action_status`, `associated_action_ids` | Unique associated action, resolution status and all matching action IDs |
| `primary_parent_id`, `primary_parent` | Recorded primary parent and resolved snapshot score/status |
| `transformation_path_json`, `path_status` | Exact stored JSON text and whether it is complete, unavailable, invalid JSON, or invalid shape |
| `action_path_length` | Number of recorded steps in this action, or null when unavailable/invalid |
| `source_mol_ids_json` | Exact stored declared-source list |
| `sources`, `sources_complete` | Declared sources plus primary parent and recorded step `second_source_id` references, resolved at the snapshot |
| `primary_root` | Root reached through primary parents only, with identity and snapshot score/status |
| `root_origin`, `root_origin_status` | Recorded seed-selection provenance, fragment source, selection rank and timestamp, or unavailable |
| `lineage_depth`, `lineage_status` | Generation edges from the primary root, with explicit ancestry completeness/error |
| `cumulative_transformation_steps`, `cumulative_steps_status` | Sum of action path lengths along that primary lineage, only when all lengths and ancestry are known |
| `provenance_errors` | Local source, action or parent inconsistencies |

The full stored path preserves step order, operations, parameters, source references
and all other recorded step fields. Parse it using `json.loads`; it is not reconstructed
from an operation summary. An explicitly stored `[]` has length zero. Missing action/path
information has null length, never zero. Invalid path text is retained for diagnosis.

Three measures are deliberately separate: a three-step action adds **3** action steps
and **1** lineage edge. A subsequent two-step action has path length **2**, lineage
depth **2**, and cumulative steps **5**. Seeds have depth and cumulative steps **0**,
but no action path. Missing ancestral paths can leave root/depth known while making
cumulative steps null. Missing/ambiguous parents, conflicting primary parents and cycles
make root, depth and cumulative steps unavailable; no partial total is presented as complete.

Linking preserves all recorded sources but assigns its endpoint to its primary parent's
root only. A missing source score remains null with its recorded status; a missing or
ambiguous source row has an unresolved reference. These are separate from primary-lineage
completeness. `sources_complete` concerns identities, not whether scores are present;
it is false when the path cannot be interpreted to check secondary-source references.

Root origin uses `agent_seed_selection` and optional introduction/finalization records,
never molecule names. `initial_vs_later_seed` is `introduced` for recorded introductions,
`initial` when covered by explicit initial finalization, and `unknown` for legacy roots
without timing provenance. Top-level `initial_seed_selection` and
`seed_evaluation_attempts` preserve the associated records in the same snapshot.

## Analysis using only the artifact

```python
import gzip
import json
from collections import Counter

with gzip.open("transformations.json.gz", "rt") as stream:
    export = json.load(stream)
generated = [r for r in export["molecules"] if r["origin"] == "generated"]
complete_paths = [r for r in generated if r["path_status"] == "complete"]
operations = Counter(step["operation"] for r in complete_paths
                     for step in json.loads(r["transformation_path_json"]))
action_lengths = [r["action_path_length"] for r in complete_paths]
complete_lineages = [r for r in generated if r["lineage_status"] == "complete"]
roots = Counter((r["primary_root"]["identity"]["mol_id"],
                 r["primary_root"]["identity"]["stereo_id"])
                for r in complete_lineages)
excluded_paths = len(generated) - len(complete_paths)
excluded_lineages = len(generated) - len(complete_lineages)
```

This counts recorded steps once per action endpoint. Do not sum cumulative lineage
step counts to obtain operation totals: shared ancestors would be counted repeatedly.
For productive-lineage analysis, separately restrict to `docking_status == "SUCCESS"`
and `score_validity == "finite"`, respecting the exported score direction. Report
incomplete-provenance exclusions; exporting a failed action does not make it successful.
