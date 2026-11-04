# Optional seed introductions

Enable optional mode explicitly for a **new run**, using normal run-settings YAML:

```yaml
seed_allowance: 10
initial_seed_target: 5
max_successful_dockings: 100
max_dock_batch: 10
```

Equivalent CLI options are `--seed-allowance 10 --initial-seed-target 5`.
The target is a recommendation, not an exact requirement: the agent may select
1–10 initial seeds, finalize that count, and introduce remaining seeds later.
There is no automatic trigger, schedule or requirement to use the allowance.
Additional seeds use verified CReM fragment membership, the configured set/radius,
and normal chemistry, property and automatic-stereochemistry validation.
As before, at least one initial seed must dock successfully before optimization
can start. Finalization is not reopened if every initial seed fails.

Without `seed_allowance`, existing fixed-count behavior remains: `n_seeds` is
required initially and later introductions are disabled. Optional mode replaces
`n_seeds` with the lifetime allowance; do not set both. The recommended initial
target must be positive and no larger than the allowance. Configuration is
persistent in `config_json`; changing seed policy on resume is rejected.

## Agent flow

1. Select initial fragments with `select_crem_seeds`. Partial initial selections
   are allowed while allowance remains.
2. Call `finalize_initial_seeds` when the chosen set is ready. Repetition returns
   the same persisted finalization. Initial selection cannot be reopened.
3. Call `dock_seeds`, then start optimization. Supplied scored poses keep their
   existing behavior but also require initial finalization in optional mode.
4. When scientifically justified, call `introduce_seed` in a new `STARTED`
   iteration before any molecule submissions, for example:

   ```json
   {
     "iteration": 4,
     "event_key": "pocket-B-root-1",
     "fragment_id": 123,
     "membership_row_id": 456,
     "rationale": "Test an alternative motif in the unoccupied polar subpocket."
   }
   ```

One introduction occupies one batch slot. Remaining slots may hold generated
candidates from existing parents. Evaluate the iteration with `dock_pending`,
including seed-only iterations. A successfully docked new root becomes eligible
for candidate submission in the next iteration.

Acceptance atomically persists the request, molecule, verified source, rationale,
timestamp and actual introduction iteration. Identical event-key retries return
the same molecule/outcome, even after allowance or output-budget exhaustion.
Different content with the same key is rejected. Invalid/duplicate submissions and
failed transactions consume nothing. Concurrent requests cannot oversubscribe the
allowance. IDs continue the unique `seed-NN` sequence; origin comes from records,
not these names. There is no separate event quota: one accepted event consumes
one lifetime seed slot. Existing leads and molecules remain available.

## Counting and retries

All accepted roots count against the lifetime allowance, including failed or stopped
ones. Seed evaluations never reduce the target of **100 successfully docked generated
molecules**. A budget-exhausted example may therefore contain 100 generated successes
plus up to 10 seed successes. Errors or legitimate `NO_VALID_ACTIONS` may still stop
earlier. Generated failures/retries do not consume successful-output capacity.

Optional mode reserves pending generated-output capacity atomically:

```text
available_generated_outputs = maximum - generated_successes - pending_generated
```

Success converts a reservation to an output. Terminal failure releases it; transient
or interrupted work stays pending and retains it. Zero available capacity with
pending molecules is not budget exhaustion: finish those evaluations. Seeds reserve
lifetime seed slots, never generated-output slots. No cancellation tool is added.

Each introduced seed is one logical molecule evaluation across retries. Persistent
attempt records are written before preparation/docking. They count selected backend
pipeline invocations, not proven physical docking-engine launches. A crash cannot be
used to infer that a pending root was never attempted. Transients reuse the root;
terminal failures retain its seed slot. Stopping records pending molecules as
`NOT_DOCKED`; the attempt history distinguishes never-started from interrupted or
uncertain work. No automatic retry limit is introduced.

Terminal attempt outcomes are committed in the same transaction as docking results.
Iteration completion and run stopping reconcile older open attempt records whose
terminal molecule outcome is already known, without another docking call. Seed-count
reports use one read snapshot, including when embedded in run-state/progress summaries.

## Recovery and analysis

Run state reports initial/introduced/lifetime counts, remaining allowance,
finalization, seed outcomes, backend invocation counts and pending introductions.
Pending/recent event lists are capped at 10 with omitted counts. Resume the existing
open iteration and call `dock_pending`; do not introduce a replacement seed. Event
identity survives scratch loss and provider rollover. Checkpoints/handoffs include
seed status and pending root IDs.

Batch feedback separates `seed_outcomes` and `generated_outcomes`. Existing `counts`
remain all-scope parent comparisons; seeds have no parent gain. Iteration docking
counters retain their generated-only meaning. Seed-only iterations may complete once
their root has a terminal outcome.

Diagnostics exclude introduced roots from generated evaluations/scaffolds, trace
descendants through the new primary root, and recognize an introduced root beating
the incumbent. The frozen `best_score_before` is never rewritten. Linking retains
all sources but assigns primary-root ancestry only once.

Export format **2** includes origin, introduction events, explicit initial finalization
and seed attempt records. Descendants retain root introduction provenance. Legacy
roots without explicit timing records retain unknown timing.

## Existing databases

Schema **23** adds seed finalization, introductions and attempt tables. Ordinary resume
does not migrate. Stop every process for an old run, back up its schema-22 database,
then explicitly run:

```bash
crem-agent migrate-run-schema --db /path/to/run.sqlite
```

Migration leaves reseeding disabled and preserves old generated-success budget
semantics. Older schemas remain unsupported. Frozen runtime/protocol checks still
apply; migration does not override them. Never migrate while a service/job is running.
Feature tests use fake docking; no real-provider or HPC campaign is launched.
