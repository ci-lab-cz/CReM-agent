# Authoritative semantics

Behavioral guarantees of the deterministic layer. These are invariants, not defaults:
the agent cannot relax them, and they hold identically in isolated and same-user modes.

## Candidate paths and tokens

- `apply_multistep_path` returns a persisted server token for one concrete
  `candidate_smiles`. Repeating the same path returns the same token and its `ready`,
  `submitted`, or `rejected` status. A ready token may be extended through an over-limit
  transient, submitted once, or atomically rejected without consuming docking budget.
  Submission replays the complete CReM path and every recorded stereo-assignment
  boundary from the persisted primary parent.
- The agent proposes explicit atom sites from `inspect_atoms` and chooses among multiple
  CReM products. At each candidate-token endpoint the service assigns at most one
  stereoisomer without materializing the full stereo space; assigned stereochemistry is
  preserved and transient steps within a single path are not sampled.
- Only the final candidate of a CReM path enters `mols`; transient intermediates are
  retained in structured action JSON.
- Intermediates must sanitize as valid single-component molecules but may violate the
  hard property limits. The final docking candidate may not.
- Canonical isomeric SMILES is unique across seeds, successes, failures, pending, and
  never-docked rows.
- Candidate insertion is internal and goes through `AgentService.submit_for_docking`,
  which enforces server-token replay and provenance validation.

## CReM access

- The CReM source DB is opened read-only for direct queries. Exact fragment application
  uses CReM's supported row-ID filtering callback, so RDKit graph editing cannot bypass
  compatibility.
- `query_compatible_fragments` runs in a disposable process under frozen run-level time
  and address-space limits. Completed calls report elapsed time, rows discovered and
  returned, truncation, and termination status. A limit breach returns `QUERY_TOO_BROAD`
  with actionable refinements instead of hanging the service. This guard does not choose
  fragments, and it does not make the exhaustive CReM lookup genuinely paginated.
- The agent may skip compatibility enumeration entirely, inspect the
  administrator-approved read-only CReM DB from its analysis environment, and propose any
  `fragment_row_id` from the configured set. `apply_crem_operation` independently
  validates set membership and exact operation/site/environment compatibility through
  pinned CReM before generating chemistry.

## Docking states and budget

- Every selected molecule is inserted as `PENDING` before preparation and docking.
  Molecule-specific failures become permanent `FAILED` rows; confirmed infrastructure
  interruptions leave the same row `PENDING` for retry.
- A molecule that a terminal `stop_run` leaves undocked becomes `NOT_DOCKED`. It was
  never evaluated by the backend, so it is neither a docking failure nor a docking
  success and never consumes budget. Every submitted molecule ends in exactly one of
  `SUCCESS`, `FAILED`, or `NOT_DOCKED`.
- External `KeyboardInterrupt`/`SystemExit` during EasyDock propagates to the caller
  after temporary-config cleanup. Results yielded before interruption remain persisted;
  unreturned molecules remain `PENDING` for restart.
- The successful generated budget is reconstructed from `parent_id IS NOT NULL`,
  `docking_status='SUCCESS'`, and a non-null raw docking score.
- Initial seed docking is explicit through `dock_seeds`; iteration 1 cannot start until
  every seed is terminal and at least one seed succeeded.
- `--protonation` accepts EasyDock built-ins or an Apptainer/Singularity `.sif` path. SIF
  images currently use the EasyDock 1.2 file protocol (`protonate -i INPUT -o OUTPUT`)
  for compatibility with the pinned MolGpKa image. This compatibility path should be
  retired once the image supports EasyDock 1.3 streaming and both modes have proven
  equivalent outputs. Container paths are resolved, validated, hashed, persisted, and
  verified on resume.

## Scores and diversity

- Raw scores are never normalized in `mols`, `agent_iterations.best_score_before/after`,
  or `run_metadata.final_best_score`. Only explicitly named `optimization_score` values
  and `agent_actions.score_change` use the larger-is-better normalization.
- Score direction is fixed and persisted at initialization. GNINA direction is derived
  from EasyDock's configured scoring mode; generic and server adapters require it
  explicitly.
- The actual score-ranked top N is evaluated directly. It is never repaired by diversity
  substitution.

## Iteration statistics

- `number_transformation_steps` counts chosen steps actually executed in tracked paths.
  `number_generated_candidates` counts products materialized or returned by tracked CReM
  calls, not the theoretical compatible space. These values and `number_chemically_valid`
  are derived from idempotent `agent_generation_events` and are never manually
  incremented.
- Production RPC generation requires an `event_key`. An omitted iteration resolves to the
  single open iteration; generation with no open iteration requires explicit
  `scope: "POSTHOC"`. Low-level `CReMDatabase` calls remain deliberately untracked
  development primitives.
- Duplicate and physicochemical counters are independently derived from idempotent events
  in `agent_rejections`.

## Termination

- `stop_run` is terminal: every optimization, search, docking, and environment mutation
  is rejected afterward. An open iteration becomes `ABORTED`, remaining `PENDING`
  molecules become `NOT_DOCKED`, and unconsumed candidate tokens are expired.
- An exact repeated stop is idempotent; a different reason or detail is rejected.
- At `remaining == 0` the reason must be `BUDGET_EXHAUSTED`, unless an unrecoverable
  failure is why the run is terminating, in which case `ERROR` is kept with its incident
  detail. Budget exhaustion is recorded separately as run state, so `ERROR` never hides
  it and `BUDGET_EXHAUSTED` never hides a failure. `NO_VALID_ACTIONS` is rejected at
  `remaining == 0`.
- The only accepted reasons are `BUDGET_EXHAUSTED`, `NO_VALID_ACTIONS`, and `ERROR`.
  A satisfactory score or diminishing returns does not justify stopping before the
  successful-docking target.
- Read-only inspection remains available after stopping. Custom analysis is stored with
  `analysis_scope='POSTHOC'` and cannot change the final run record.

## Immutable-input drift

A frozen run input, docking protocol, or archived dependency that changes under a live
run is reported as `IMMUTABLE_PROTOCOL_DRIFT`, with `retryable: false`, the affected
`component`, and a logged `incident_id`. It is an operator-side integrity failure the
agent is forbidden to repair, so it is deliberately distinguishable from an ordinary
recoverable `ConfigurationError`: the contract tells the agent to stop the run with
`ERROR` and quote the incident ID rather than investigate or retry. The category
survives the RPC envelope with its incident ID intact.

The docking protocol reuses the `tool_source_sha256` recorded in its own frozen
manifest rather than re-reading the source tree, so editing the development checkout
during a run cannot invalidate an in-flight docking batch.

## Migrations and restart

`schema_migrations` records the schema created during initialization. Ordinary resume
requires the current schema and performs no migration or counter-reconciliation writes.
Older or unversioned run databases are not automatically upgraded or certified during
resume; initialize a new isolated run through the trusted administrator path instead.

The run schema retains its intended EasyDock/CReM-opt-compatible `mols` layout without
repurposing raw score or pose fields.

On resume, archived and ordinary external inputs are checked by hash; the very large
immutable CReM DB is checked by filesystem identity, schema, and selected set. Mutable
docking YAML inputs and scripts are copied into service-owned storage. Run-owned files
are stored as containment-checked paths relative to the movable run root, while immutable
external dependencies remain absolute, hashed, and explicitly registered. Bare executable
names are resolved once with `shutil.which()` and their absolute path, hash, and reported
version are recorded; OCI images must be digest-pinned.

Production initialization builds a hidden sibling run directory and publishes it with one
atomic rename, only after metadata, inputs, protocol, optional seeds, SQLite WAL, and
provenance all validate. Same-user initialization similarly publishes a completed sibling
SQLite database with `os.replace()`.

Each run receives its own frozen docking-protocol manifest at initialization, covering the
backend, score direction, CPU allocation, protonation, archived target/config files,
executable and container dependencies, relevant package versions, and deterministic tool
source. It is verified before every real docking call. Different runs may deliberately use
different protocols for different targets; no global protocol allowlist or cross-run
equality requirement is imposed.

All known SMILES, pending states, successful budget, incomplete iteration, and the latest
immutable state snapshot are reconstructed from SQLite.

### Docking-batch progress

`dock_pending` and `dock_seeds` return a compact `progress` summary derived from
one authoritative SQLite read, without additional persisted counters. Gains are
optimization-oriented: positive means improvement for either score direction.
Per-candidate fields report gain over the primary parent, strict improvement over
`agent_iterations.best_score_before`, and gain over that fixed pre-iteration best.
For link paths, the reference is the best-scoring primary parent or explicitly linked
`second_source_id` molecule across the path. Missing references produce null gains.
Seed and generated best raw scores are reported separately across the entire run.

Counts of improved, unchanged and worsened candidates compare against the primary
parent; failed, pending, not-docked and uncomparable counts are separate. The
`beat_iteration_best` count is an additional, overlapping diagnostic. A large gain
over a weak parent can therefore coexist with no improvement over the incumbent.
Gains within the shared 1e-6 numerical tie tolerance are unchanged. Seeds have no
parent-relative gain.

Normal responses cover IDs attempted by that docking call (`scope: batch`). An
already-complete retry returns iteration-wide feedback (`scope: iteration`), since
no new batch was attempted. Counts cover the full scope; per-molecule details are
limited to 20 records in molecule-ID order, with `candidates_truncated` indicating
additional records. Detailed molecule results remain available through existing tools.
