# CReM Agent Tools

This standalone repository is a deterministic scientific tool layer for an external long-running Codex or Claude session. The external agent is the molecular-search policy. This code does not choose parents, sites, operations, fragments, ranking methods, or exploration/exploitation strategies.

The agent must be run through the user's interactive Codex/Claude subscription session. This repository does not call hosted LLM APIs, use OpenAI/Anthropic SDKs, accept or read API tokens/keys, or require an API billing account. Subscription authentication stays entirely outside the repository and its run databases.

## Pinned scientific stack

- CReM `dev`: `0.3.2.dev20+gbd6d83a3b` (commit `bd6d83a3b`)
- CReM DB: schema v2, selected set fixed per run (default `chembl33_sa25_noalerts`)
- EasyDock: latest stable `1.3.1`
- ProLIF: installed from upstream `master` as explicitly required; every run records its resolved Git commit from PEP 610 metadata
- RDKit: `2026.03.5` in the supplied `crem-agent` environment

Run metadata records exact installed versions, VCS provenance when available, input hashes, score direction, CPU allocation, limits, and run configuration. The 44 GB `v2.db` is an immutable external input and is intentionally ignored by Git.

## Install

The supplied environment has already been populated during implementation. To reproduce it in another environment:

```bash
python -m pip install -e '.[test,docking,analysis]'
```

The analysis extra intentionally tracks ProLIF `master` per the experiment requirement. Inspect `run_metadata.dependency_versions_json` for its exact resolved commit. Docking executables and licensed/containerized protonation backends remain backend-specific external requirements.

The autonomous agent may install additional scientifically useful packages into `crem-agent` when needed. It must state the purpose, avoid changing the pinned CReM/EasyDock/ProLIF stack during an active run, and call `record_environment_snapshot` afterward so exact versions and VCS commits are retained in the run DB.

## Initialize and call tools

```bash
crem-agent initialize_run \
  --output experiment.agent.db \
  --crem-db ./v2.db \
  --crem-set chembl33_sa25_noalerts \
  --backend qvina \
  --docking-config config.yml \
  --receptor receptor.pdbqt \
  --protonation /home/nikonena/projects/gencrem/molgpka.sif \
  --seed 42

crem-agent call --db experiment.agent.db inspect_crem_db --json '{}'
crem-agent call --db experiment.agent.db query_seed_fragments --json '{"limit":20,"offset":0}'
```

`call` accepts its JSON object from stdin when `--json` is omitted. Every response is a compact JSON object with either `ok: true` or a structured error.

The interface includes:

- run/state: `inspect_run_state`, `resume_run`, `start_iteration`, `finish_iteration`, `stop_run`, `summary`;
- seeds/CReM: `query_seed_fragments`, `select_crem_seeds`, `inspect_crem_db`, `inspect_atoms`, `query_compatible_fragments`, `inspect_fragment`, `apply_crem_operation`, `apply_multistep_path`, `enumerate_stereoisomers`;
- candidates: `get_candidate_properties`, `filter_candidates`, `deduplicate_candidates`, `record_hypothesis`, `record_rejection`, `record_shortlist`, `submit_for_docking`;
- docking/results: `dock_seeds`, `dock_pending`, `get_docking_results`, `list_best_molecules`, `inspect_molecule`, `inspect_pose`, `get_budget_status`, `get_top100_status`;
- optional analysis: `inspect_target`, `analyze_interactions`.
- environment audit: `record_environment_snapshot` after installing an additional scientific package.

Use `AgentService` and the read/query methods of `RunRepository` and `CReMDatabase` for typed orchestration in a persistent agent session. Candidate insertion is intentionally internal and must go through `AgentService.submit_for_docking`, which enforces server-token replay and provenance validation.

## Important semantics

- `apply_multistep_path` returns a persisted server candidate token. It can extend an earlier token through an over-limit transient. `submit_for_docking` accepts that token, replays the complete CReM path from the persisted primary parent, and rejects any provenance mismatch.
- The agent proposes explicit atom sites from `inspect_atoms`, chooses among multiple CReM products, and selects stereochemistry whenever it is unassigned, including at transient path steps. The tool validates these choices but does not silently choose them.
- Only the final candidate of a CReM path enters `mols`; transient intermediates are retained in structured action JSON.
- Intermediates must sanitize as valid single-component molecules but may violate the hard property limits. The final docking candidate may not.
- Every selected molecule is inserted as `PENDING` before preparation/docking. Molecule-specific failures become permanent `FAILED` rows; confirmed infrastructure interruptions leave the same row `PENDING`.
- Canonical isomeric SMILES is unique across seeds, successes, failures, and pending rows.
- The successful generated budget is reconstructed from `parent_id IS NOT NULL`, `docking_status='SUCCESS'`, and non-null raw docking score.
- Raw scores are never normalized in `mols`. Score direction is fixed and persisted at initialization. GNINA direction is derived from EasyDock's configured scoring mode; generic/server adapters require it explicitly.
- `--protonation` accepts EasyDock built-ins or an Apptainer/Singularity `.sif` path. Container paths are resolved, validated, hashed, persisted, and verified on resume.
- The actual score-ranked top N is evaluated directly. It is never repaired by diversity substitution.
- `number_transformation_steps` counts selected path steps; `number_generated_candidates` counts products CReM actually enumerated. A legacy `number_generated` column, if present in an upgraded database, is not written. Duplicate and physicochemical counters are updated only by their filtering tools; `record_rejection` is logging-only.
- Initial seed docking is explicit through `dock_seeds`; iteration 1 cannot start until every seed is terminal and at least one seed succeeded.
- The CReM source DB is opened read-only for direct queries. Exact fragment application uses CReM's supported row-ID filtering callback, so RDKit graph editing cannot bypass compatibility.

## Migrations and restart

`schema_migrations` records idempotent migrations. Existing EasyDock/CReM-opt-compatible `mols` tables are augmented without repurposing raw score or pose fields. On resume, current input hashes are checked against initialization metadata; docking YAML and its referenced files are archived in SQLite. All known SMILES, pending states, successful budget, incomplete iteration, and latest immutable state snapshot are reconstructed from SQLite.

## Reference discrepancies followed deliberately

- CReM-opt's GA, population/archive, selection, survival, convergence, and implicit search heuristics were not copied.
- The standalone `mols` schema remains the specified EasyDock-compatible schema; optional CReM-opt analysis/GA extension columns are deliberately not copied.
- CReM-opt's special ringless diversity key was not reused. Final diversity uses exact canonical Bemis–Murcko scaffolds, with an empty scaffold for ringless molecules.
- CReM-opt historically inferred score direction from the backend name. This tool persists the actual configured direction because GNINA can produce either affinity/minimizing or CNN/maximizing scores.
- The corrected specification allows over-limit transient intermediates; only their chemical validity and absence of path cycles are enforced before the final hard filter.
- EasyDock 1.3.1 has no declared package dependencies despite unconditional imports. The docking extra explicitly lists the minimal observed core dependencies.

## Validation

```bash
PYTHONPATH=src conda run -n crem-agent pytest
```

The suite uses fake docking for state/budget tests and the supplied schema-v2 DB for read-only CReM/set/capped-fragment integration checks.
