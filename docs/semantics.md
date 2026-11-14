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
atomic rename, only after metadata, inputs, protocol, optional seeds, SQLite state, and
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

### Run SQLite durability and failure handling

Private run databases use rollback `journal_mode=DELETE` and writer
`synchronous=EXTRA`. The extra synchronization covers rollback-journal deletion.
The immutable shared CReM fragment database has a separate, unchanged policy.
Connections returned by `schema.connect` commit or roll back on context exit and
then close, including exceptional exits and failed setup. Borrowed repository
connections remain owned by their callers. Backup/export connections close before
publication; exports retain their consistent read transaction until collected.

Service startup checks database integrity, including indexes. SQLite performs normal
hot rollback-journal recovery after interruption; journals must never be removed
manually. Detected corruption creates a private persistent quarantine marker and
returns non-retryable `DATABASE_CORRUPT`. Subsequent service requests and restarts
remain blocked pending operator review. The runner preserves this error rather than
retrying it or changing the scientific stop reason. Preserve the database, sidecars,
quarantine marker and logs; this feature does not repair corrupted runs.

Existing WAL databases fail closed with `DATABASE_POLICY_REQUIRED`. With **all**
services, runners, monitoring and analysis connections stopped, an operator can run:

```bash
crem-agent prepare-run-sqlite --db /state/RUN/run.sqlite --backup /backups/RUN-before-policy.sqlite
```

The command checks the database role and integrity under an exclusive lock, creates
a new verified backup without overwriting existing files, and converts the original
to DELETE mode. It does not repair/reindex, change scientific rows, or bypass frozen
runtime/source validation on resume. Keep the backup and follow the normal compatible
resume procedure. Never use this command on the shared fragment database.

Rollback mode avoids WAL's same-host shared-memory requirement, but still requires
reliable filesystem locking, synchronization and atomic file operations. All clients
must honor SQLite locking; independent replicas need separate run databases. Full
startup integrity checks and stronger synchronization add I/O cost. These changes
reduce known risks; they do not establish the cause of historical corruption or prove
resilience to every storage/power failure. Validate the actual target filesystem.

### Docking invocation accounting

`dock_pending` and `dock_seeds` return allocation and docking outcome counts, without
an automatic score-progress summary. The `invocation` section reports selected IDs,
newly completed successes/failures and still-pending molecules from the attempted IDs'
authoritative outcomes. An already-complete retry reports zero selected and newly
completed evaluations. Scores and search diagnostics remain available on demand.

### Live search diagnostics

Call `get_search_diagnostics` with `{"window_evaluations":30,"limit":5}` when progress
is unclear. It is an ordinary read-only scientific tool, available during docking and
on stopped runs. One read-only transaction captures molecule outcomes, actions, frozen
iteration baselines and iteration statuses; no diagnostic counters are persisted.
Booleans are rejected as integers. Window size is 1–200; detail limit is 1–10.

The window includes whole generation iterations, newest first, until it contains the
requested number of generated `SUCCESS` records with finite scores. Trailing failure,
pending and empty iterations are included. Whole-iteration overshoot and insufficient
history are explicit. `FAILED`, `PENDING`, and `NOT_DOCKED` remain distinct, and invalid
successful scores are reported rather than assigned zero. Seeds establish reference
scores and never count as generated evaluations. Open, failed and aborted iterations'
persisted results participate immediately. `snapshot_partial` identifies an unfinished
latest iteration or pending molecules.

All gains use optimization score differences, preserving raw backend scores in output.
The common numerical tie tolerance is **1e-6 score units**: larger positive gains improve,
larger negative gains worsen; gains within the tolerance are unchanged. This tolerance
has no biological interpretation. Parent and best-source comparisons use successful,
finite-scored references. A multi-step action contributes exactly one endpoint outcome.

Historical comparisons use the unchanged `agent_iterations.best_score_before`, never a
reconstruction from current lower-iteration rows. The iteration-grouped no-improvement
statistic finds the highest generation iteration with a scored outcome beating its frozen
baseline, excludes that entire iteration, and counts current scored outcomes in later
iterations. Relevant missing baselines make this statistic unavailable; baseline coverage
is reported. With no identified improving iteration, the seed baseline is named when
available. `no_current_generated_score_beats_best_seed` describes the present snapshot.
**None of these counts establishes docking-result arrival order or a chronological lower
bound.** Later results from earlier iterations can change the current incumbent; boundary
gain is not necessarily gain produced by the selected window.

Scaffold statistics cover scored generated evaluations only. The authoritative scaffold
is RDKit's Bemis–Murcko scaffold after removal of explicit H vertices, serialized as
canonical isomeric SMILES; it is not a generic scaffold or separately neutralized here.
Empty scaffold strings count as ringless evaluations, not one shared scaffold. “New”
means absent from scored generated records in earlier generation-iteration groups,
excluding seeds; this does not establish chronological discovery or chemical novelty.

Lineage summaries follow only recorded primary parents to seed roots. Memoized traversal
reports missing, conflicting and cyclic ancestry instead of guessing. Recent counts and
shares use the selected window; the best generated descendant and its seed-relative gain
use the whole current snapshot. Linking is assigned to its primary root, not both roots.
Shares use all recent successful generated evaluations, including those whose ancestry
cannot be resolved, so reported root shares need not sum to one.

Direction groups use the same primary parent, ordered operation sequence, sorted first
step attachment IDs (including the second site), first radius, and sorted recorded source
IDs. Exact fragment IDs are excluded. Counts are per endpoint, with separate failures and
mean/best comparable parent gain; at most three action IDs provide examples. Groups with
one candidate are labelled `repeated: false`. Roots and directions sort by recent scored
count descending, then a stable ID/group key—not by an inferred exhaustion ranking.

Example evidence (abbreviated):

```json
{
  "window": {"requested_evaluations":30,"actual_evaluations":32,"overshoot":2},
  "recent_parent_comparisons": {"improved":18,"unchanged":2,"worsened":12,"uncomparable":0},
  "recent_beating_frozen_incumbent":0,
  "iteration_grouped_no_improvement": {
    "available":true,
    "last_incumbent_improving_iteration":3,
    "successful_evaluations_in_strictly_later_iterations":32
  }
}
```

This is evidence about the search, not a local-minimum diagnosis or a required action.
The response is limited to 8 KiB of compact JSON (ASCII-escaped transport representation).
Aggregates and definitions take priority over detail groups; whole trailing groups are
omitted with explicit total/returned/omitted counts. Identifiers and evidence are never
silently shortened. The full diagnostic is requested on demand, not injected into every
prompt. Docking invocation accounting retains its attempted-ID scope; an empty retry
reports zero selected IDs and new completions.
