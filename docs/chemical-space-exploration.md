# Adaptive chemical-space exploration

This experimental strategy lets an agent investigate promising chemical families
before concentrating on local improvements. It is intended for controlled
comparisons. Its effect on molecular optimization has yet to be established.

Use the existing isolated-run environment, docking configuration, immutable CReM
database and [local run settings template](../example/run_settings.yml). Copy the
template into a fresh run directory and set its database, docking, receptor,
workspace and state paths. For de novo experiments, omit `input_seed_smiles` and
`seed_poses`. Keep target inputs, docking settings, CReM constraints, model,
effort and initial budget comparable across arms. Give every replica its own
run ID and record its random seed.

Set the same two budget fields in every experimental arm:

```yaml
n_seeds: 10
max_successful_dockings: 1000
```

Choose one strategy object per run:

| Experiment | YAML setting |
|---|---|
| Original baseline | Omit `search_strategy`, or use `search_strategy: {mode: original, transformation_potential: false}`. |
| Potential-only ablation | `search_strategy: {mode: original, transformation_potential: true}` |
| Auto, potential disabled | `search_strategy: {mode: auto, transformation_potential: false}` |
| Auto, potential enabled | `search_strategy: {mode: auto, transformation_potential: true}` |
| Scheduled 80/20, potential enabled | `search_strategy: {mode: scheduled, exploration_fraction: 0.8, transformation_potential: true}` |
| Other scheduled splits | Change the exploration fraction to a value in [0, 1]. Examples include 0.2, 0.5 and 0.9. The endpoints are exploitation-only and exploration-only controls. |

The potential-only experiment measures access to availability information with the
original scientific guidance. Auto lets the agent choose and revisit a phase
based on budget, target evidence and recent progress. An auto decision takes
effect at iteration start and stays with the iteration across recovery.

Scheduled uses the decimal floor of the requested fraction times the successful
generated-docking budget. The first iteration starting at or beyond that boundary
uses exploitation. A producing iteration keeps its phase for all its outcomes,
including a batch that crosses the boundary. The recorded requested split,
realized successful allocation, crossing iteration and overshoot may differ.
Seed evaluations, failures and duplicate attempts do not advance the budget.

After preparing the configuration, use the installed entry point from the
project's approved local environment:

```bash
crem-agent isolated-run --config /path/to/experiment/run_settings.yml
```

To use a local source checkout from the repository root:

```bash
PYTHONPATH="$PWD/src" python -m crem_agent.cli isolated-run \
  --config /path/to/experiment/run_settings.yml
```

Resume with the same configuration and pinned tool environment. The saved
strategy is inherited when omitted and an explicitly conflicting strategy is
rejected. Original configurations keep the original defaults.

## Potential queries and diagnostics

When enabled, `get_transformation_potential` accepts `grow` or `mutate`, a radius,
one `molecule_id` or `smiles`, and optional `parameters` and `replace_ids`.
Use the authoritative CReM input atom indices. The managed service requires
an active provider capability for this resource-consuming read. It is available
before seed selection and between iterations.

A replacement occurrence is a yield from the pinned CReM iterator. The same
replacement row may occur in multiple contexts. Counts do not measure unique
sites, products or scaffolds. Compare effective constraints, scope, and limits
before interpreting differences. Capped counts are observed lower bounds and
equal capped counts do not establish equality. Timeout, memory-limit and worker
errors have null counts. A `worker_cleanup_failed` status is an operational
failure with a null count, even if the worker produced a result. The service
blocks new potential workers in that process until the retained worker exits
and can be reaped. See the returned effective limits for each query.

Use `inspect_run_state` for the current phase and allocation and
`get_search_diagnostics` for bounded phase outcomes and recent primary-parent
comparisons. The latter uses Morgan bit fingerprints, radius 3, 2048 bits,
chirality disabled. Novelty is a retrospective snapshot calculation against
scored seeds and earlier generation groups. It reports how many eligible
references were actually compared, up to the most recent 256 in deterministic
generation/ID order. A subset gives an upper bound on full-set novelty.
No comparator yields null. Heavy atom deltas are supported. Exact changed-atom
counts require atom correspondence and are unavailable.

## Collect a run for analysis

After the run is quiescent, use the operator-owned source database in the
configured state directory. Keep the original SQLite database and its consistent
backup, the experiment configuration and input provenance, and the journal.
The export contains phase decisions in `search_phase_decisions`, per-molecule
producing phase, scores, primary-root provenance and full transformation paths.
The frozen budget at each decision and resulting docking statuses support
reconstruction of realized allocation.

```bash
crem-agent export-transformations \
  --db /path/to/service-runs/my-run/run.sqlite \
  --run-id my-run --output /path/to/collection/transformations.json.gz
cp -p /path/to/service-runs/my-run/run.sqlite.transformation-potential.jsonl \
  /path/to/collection/
```

The journal exists once a potential observation has been started. Collect it
separately from the transformation export. Copy analysis artifacts and the run's
operator metadata as needed. Keep private provider homes and credentials out of
shared scientific collections.

Parse the journal as one JSON object per newline and join exactly one `started`
with exactly one `finished` by `query_id`. The start holds run, session, active
iteration and phase, input identity, radius and request conditions. The finish
holds the backend observation, effective conditions, status, observed count and
elapsed time. Agent evidence may reference that ID and remains a separate source.
Before the first iteration or between iterations the active iteration and phase
are null. Compare `latest_iteration_id` for between-iteration placement.
A missing finish is an interrupted or incompletely recorded observation. Flag
duplicate phases of a query, missing starts and malformed lines as coverage gaps.
A partial trailing line blocks further queries. Preserve the journal, recover
only complete newline-delimited records in an operator-controlled copy after
stopping writers, and record the gap before restoring a usable journal. A full
or unavailable journal returns an explicit error before launching a worker.

### Journal durability

The journal accepts only strict JSON. An invalid start is rejected before a
worker runs. If a finished record cannot be serialized, the query fails
explicitly and its valid start remains unmatched. Treat that query as missing
an observation.

Session rollover and process restart reuse the same run-specific journal.
During ordinary process interruption, a fully written start can remain without
a finish. Interruption during an append can leave a partial line, which blocks
further queries until the operator recovers the journal as described above.

Appends are unbuffered at the Python level and use the operating system's write
path. A completed write does not guarantee persistence through abrupt host or
storage failure. Those failures can lose recent records or leave partial data.
The journal does not call `fsync()` per query and cannot guarantee detection of
records lost entirely.
