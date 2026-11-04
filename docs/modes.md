# Modes feedback

Modes describe productive chemical coverage. They impose no quotas, penalties,
allocation, interventions or stopping rules. Scaffold counts remain descriptive too;
`get_top100_status` now labels its configured-target comparisons as descriptive legacy
comparisons, without scientific-success satisfaction flags.

## Population, fingerprints and grouping

The population contains generated molecules with `docking_status=SUCCESS` and finite
scores, regardless of whether their generation iteration is open, complete, failed or
aborted. Seed-selection records identify seeds; the existing initial-root convention
(iteration zero, no parent or action) also identifies initial seeds. Seeds are excluded
from Modes and reported separately as total seeds, valid scored seeds and best scored
seed. Failures, pending, not-docked and invalid successful scores are reported as
exclusions, never assigned zero scores.

The implementation matches `fingerprint()` and `modes()` in the offline
`scripts/analyze_tool_settings.py`: RDKit Morgan radius **3**, **2,048 bits**, generator
defaults (including chirality **off**, count simulation off, bond types and ring
membership on), parsed directly from stored SMILES. No additional neutralization or
SMILES canonicalization is applied. The full generator JSON plus RDKit version forms
the fingerprint configuration identity. The offline report's outer SAS/negative-score
filters are not part of this tool's population definition.

Sort scores best first using the run's direction, then lexical exact SMILES, molecule
ID and stereo ID. Keep the best row per exact SMILES. Select the best unassigned row as
a representative and assign every remaining unassigned molecule with Tanimoto **>=0.5**
to that representative. Repeat. Each molecule belongs to its first covering
representative. Members need not be mutually similar; this is not connected-component
clustering. Distinct stereoisomer SMILES remain distinct members even when their
fingerprints are identical with chirality off.

`eligible_generated_count` counts unique exact-SMILES molecules;
`successful_generated_evaluations` counts qualifying records before deduplication.
`exact_smiles_duplicates_collapsed` reports their difference. Current run schema normally
prevents duplicate exact SMILES. Tied duplicate rows are resolved by the full identity
ordering above, preserving a deterministic representative record.

## Competitive and recent coverage

The competitive band is fixed at **1.0 raw score unit**, inclusive: scores <= best+1
for minimization or >= best-1 for maximization. No tie tolerance widens the cutoff.
This is a heuristic, not evidence of equivalent activity. Group the full population
once; competitive membership is a subset of this grouping. Since competitive molecules
form a best-first prefix, their representatives and assignments equal independently
grouping the competitive subset.

Recent activity uses whole generation-iteration groups, newest first, until at least
30 successful finite-scored generated records are included, or all history is used.
Trailing failure/pending-only iterations remain in the window. The response reports
requested/actual counts, inclusive iteration range, overshoot and excluded outcomes.
With duplicate SMILES, each recent qualifying record is assigned to its exact SMILES'
current Mode. Counts therefore describe evaluations assigned to the **current**
grouping. They establish neither docking-arrival chronology nor persistent Mode
histories or per-Mode score improvement.

Modes depend on ordering and representatives, are not natural chemical clusters, and
can regroup or decrease in count as better molecules arrive. There is no historical
Mode ID. Use the representative's identity as a current-snapshot reference.

## Tools

```bash
crem-agent call --run RUN get_modes_status --json '{}'
crem-agent call --run RUN get_mode_members --json \
  '{"representative":{"mol_id":"001-000001-00","stereo_id":0},"limit":25}'
```

The socket/`--run` scopes every identity to a run. Within that run identities contain
both `mol_id` and `stereo_id`; together with run ID these are the full molecule key.
Bare or ambiguous representative references are not accepted. Primary-root ancestry
follows the recorded primary parent only, including for linking. Missing parents,
conflicting action/parent records, ambiguous references and cycles produce explicit
`provenance_limitation` values and a null root instead of a guessed root.

`get_modes_status` returns aggregate counts, best generated/seed records and:

- Up to five competitive representatives in score order, with total unique membership,
  competitive membership, recent assigned evaluation count, and up to five distinct
  primary-root identities. Root total/returned/omitted counts and unresolved-member
  counts make limitations explicit.
- Up to ten generated molecules ranked by score without diversity filtering, with
  nonnegative direction-normalized gap from best, current representative, root or
  provenance limitation, and competitive-band membership.

For example, a minimized best generated score of -10 produces cutoff -9; a member at
-9 is competitive and has `gap_from_best=1`. A member at -8.9 is outside the band even
if it represents otherwise uncovered chemistry. The best seed score is independent of
this cutoff.

Both Modes tools are bounded to **8 KiB of rendered CLI output**, including JSON
indentation, the success envelope and the terminating newline. Required aggregates and
scope definitions survive before optional trailing details; total/returned/omitted
counts report omissions. `details_truncated` identifies additional size-based trimming.
Nested root lists have their own counts. Oversized mandatory metadata or a single
unpageable record fails clearly rather than truncating identities.

Membership defaults to 25 records, maximum 100, further bounded by 8 KiB. Ordering is
score, SMILES, molecule ID, stereo ID. Follow `next_cursor` while `has_more` is true.
`total` counts all members; `returned` counts this page; `omitted=total-returned`
includes prior and subsequent pages. `offset` identifies the page position.
Cursors bind the representative, population/provenance/iteration snapshot and full
fingerprint configuration. A changed snapshot returns `stale_snapshot_or_reference`;
a molecule that is no longer a representative returns `stale_reference`. Refresh
status and start paging again; pages are never silently mixed.

After docking, `progress.modes` contains only current-run aggregate coverage, best
generated identity/score, direction, band/cutoff and snapshot ID. Its scope is explicitly
`current_run_snapshot`; existing invocation-scoped progress and retry accounting retain
their meanings. Summary and progress inputs are read in the same read-only transaction.
Live tools can also be called before an iteration or docking batch finishes.

## Cache and performance

Each run repository owns a lazy in-memory LRU of at most **4,096 fingerprints** keyed
by exact SMILES and the complete fingerprint configuration (including RDKit version).
Provider rollovers retain the service's cache; service restarts rebuild it lazily.
There are no persistent cache files or cross-run shared caches. Grouping is recomputed
on each snapshot; an incremental assignment could retain obsolete representatives.
No all-pairs similarity matrix is constructed. Worst-case grouping remains quadratic.

Run the disposable local benchmark with the project Python environment:

```bash
PYTHONPATH=src python example/benchmark_modes.py
```

It uses 100 and 1,000 distinct valid SMILES from RDKit's bundled NCI sample and temporary
read fixtures, synthetic finite scores and ten-molecule iteration groups. It times the
complete production tool (read transaction, fingerprints, grouping, statistics,
response bounding and final CLI-envelope serialization), without docking or provider calls.
Database creation and fixture parsing are outside the timing. Cold/warm refer to the
fingerprint LRU, not operating-system disk cache.

Local observations (five samples per case, RDKit 2026.03.5):

| Molecules | Modes | Cold median / max | Cached median / max | Response bytes |
|---|---:|---:|---:|---:|
| 100 | 96 | 8.92 / 10.22 ms | 2.45 / 3.43 ms | 8,181 |
| 1,000 | 796 | 94.67 / 108.80 ms | 50.48 / 53.75 ms | 7,771 |

These are fixture measurements, not production guarantees. Chemical composition,
number of representatives, filesystem latency and ancestry shape affect runtime.
