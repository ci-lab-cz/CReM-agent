# Bounded seed browsing and structure search

Seed discovery uses the run's immutable CReM DB, selected set, and lowest allowed
radius (3 by default). Search is read-only: no query selects seeds, consumes seed
allowance or spends docking budget. Final selection still verifies membership,
samples stereochemistry where needed, recalculates capped-molecule properties and
enforces the run's physicochemical limits.

## Tools

`query_seed_fragments` keeps its existing list response and shallow-page ordering:

```json
{"limit":20,"offset":0,"min_frequency":1}
```

Results are eligible membership rows ordered by row ID, deduplicated by canonical
isomeric H-capped SMILES. The first matching membership represents each molecule.
Offset is in this filtered/deduplicated sequence, never a raw SQL offset. Valid
unfiltered shallow queries keep their previous identities, ordering and properties.
Each source row is visited once per request; prefixes are no longer repeatedly
materialized, canonicalized and discarded as the scan doubles. There is no cache
and separate page requests still process their bounded prefix.

For exploration beyond that prefix, use `sample_seed_fragments`:

```json
{
  "limit":20,
  "sampling_seed":42,
  "min_frequency":2,
  "filters":{"mw":{"min":100,"max":300},"logp":{"max":3}},
  "smarts":"c1ccccc1"
}
```

The response contains `fragments`, `query`, `method`, `uniform_sampling:false`,
`complete`, and `metrics`. Omitted sampling seed defaults to the run's master seed.
Signed 64-bit integer seeds are supported, including negative run seeds.
The same immutable DB, seed and parameters reproduce the same ordered pool when
the request completes. Use a different seed to request another pool; pools may
overlap and a different seed need not produce different chemistry in a small set.
There is no requirement to choose the first N fragments or accept a random result.

Sampling chooses reproducible pseudorandom anchors over the membership row-ID range
and reads forward windows of up to 64 membership rows. **It is not uniform sampling
of unique molecules or eligible memberships.** Gaps, membership density, filtering,
forward windows and canonical deduplication introduce bias. Sampling never falls
back to prefix browsing or full-table `ORDER BY RANDOM()`.

For known identities, use `get_seed_fragment`:

```json
{"fragment_id":123,"membership_row_id":456}
```

It returns `fragment`, `membership_verified:true`, method/query metadata and metrics.
It reuses the existing exact seed-membership validator and never enumerates preceding
pages. Both IDs must be positive integers. It does not return detailed environments
or replace final selection validation.

## Physicochemical and SMARTS filters

Browsing and sampling accept optional `filters` on **stored database columns**:
`mw`, `logp`, `rtb`, `tpsa`, and `fcsp3`. Each accepts finite inclusive `min` and/or
`max` bounds; unknown columns and arbitrary expressions are rejected. Values use
parameterized SQL applied only to bounded membership-ID batches. Restrictive filters
cannot turn a nominal one-result query into an unlimited full-table search.

Stored columns describe the source database fragment representation and are only
preliminary filters. Returned `properties` are recomputed from the actual capped
molecule; they need not equal the stored columns. Seed selection uses those actual
properties for hard run limits. `min_frequency` is a positive integer.

`smarts` is one RDKit SMARTS pattern, 1–512 characters, evaluated against canonical
isomeric capped SMILES using chirality-aware substructure matching. Usual RDKit
implicit-H SMARTS semantics apply; no explicit hydrogen vertices are added. A SMARTS
pattern is data, not Python or SQL code. Invalid patterns return `ConfigurationError`.
SMARTS parsing/matching, canonicalization and property computation run in the same
bounded worker as SQL. No separate workspace script is needed for routine searches.

## Work bounds and errors

Each browsing, sampling or lookup request runs in a disposable spawned process.
The parent supervises its wall time and terminates/joins it on timeout or interruption.
Linux address-space limits bound worker memory; failure to establish that limit
fails closed. SQLite also has a cumulative progress-handler ceiling of approximately
10 million virtual-machine instructions. Responses are limited to 512 KiB of compact
JSON. No source database, provider, docking or authoritative run-state behavior changes.

Defaults (separate from compatible-fragment-query limits):

```yaml
seed_query_timeout_seconds: 30
seed_query_memory_mb: 8192
seed_query_max_rows: 20000
seed_query_max_offset: 1000
```

Equivalent CLI options replace underscores with hyphens. These settings are stored
in the run configuration and checked on resume. They do not retune CReM compatibility
queries. A supported offset is a ceiling, not a promise that every filtered page
can be found within the work budget.

Huge offsets fail parameter validation before a worker or scan starts; they are never
clamped. Reaching a row/time/memory/SQL/response limit returns `QUERY_TOO_BROAD` with
`complete:false` and an actionable reason. **No partial pool/page is returned as a
complete result.** Failure to find a requested random pool within its budget does
not mean eligible chemistry does not exist. Browsing returns a shorter list only
after actually reaching the end of its ordered source. Refine filters, lower limit,
request a different random pool, or look up a known identity.

Metrics distinguish membership rows read into bounded windows (`rows_examined`,
including revisits across sampling windows), joined/filter-passing rows processed,
approximate SQLite VM steps, elapsed time and worker peak RSS (KiB on Linux).
These are not physical I/O counts or a claim to count every internal SQLite row
visit. On parent-enforced termination, progress counts are the last reported values
and can lag work in flight. In isolated runs, successful query metrics and sampling
provenance append to persistent `<run>/logs/seed-queries.log` (mode 0600), with the
provider/session tags used by other progress logs. This does not depend on the root
logger's level. The browse response remains a list; sampling/lookup also return metrics.
Internal `database_exhausted` is true only after the ordered source is confirmed
fully processed; stopping early to fill a page does not establish exhaustion.

## Local validation measurements

Non-mutating tests against the available 44 GB DB, using default bounds:

| Request | Wall time | Membership rows read | Worker peak RSS |
| --- | ---: | ---: | ---: |
| Browse 20, offset 0 | 0.28 s | 256 | 99 MiB |
| Browse 5, offset 500 | 0.80 s | 4,352 | 101 MiB |
| Browse 5, offset 1,000 | 1.25 s | 11,264 | 102 MiB |
| Random 10, MW/logP filters and benzene SMARTS | 0.28 s | 896 | 100 MiB |
| Offsets 80,497 and 5,000,000 | <0.001 s | 0 | No worker |

These are workstation observations, not cluster guarantees. The 20,000-row ceiling
covers measured shallow browsing with margin; the 30-second timeout permits substantial
slowdown while preventing minute/hour-long service blockage. The conservative 8 GiB
virtual-address-space ceiling accommodates scientific-library mappings and matches the
existing worker default; expected physical usage in these tests was around 100 MiB.
The DB identity and pre-existing zero-length WAL/32 KiB SHM sidecars were unchanged.

Cursor/index pagination and guaranteed-uniform eligible-molecule sampling are not
implemented. No cache, index, database copy or campaign deployment is created by this
patch. Running campaigns must be handled separately by their operator.

## SMARTS for transformation-fragment selection

`query_compatible_fragments` accepts optional **top-level** `fragment_smarts`:

```json
{
  "operation":"grow",
  "smiles":"CCO",
  "radius":3,
  "replace_ids":[0],
  "parameters":{"min_atoms":1,"max_atoms":4,"mw":{"range":[20,120]}},
  "fragment_smarts":"[#8]",
  "limit":20,
  "offset":0
}
```

CReM first authorizes fragments for that exact parent, site, operation, radius and
parameters. SMARTS then matches their **H-capped fragment representation**, not
attachment-point dummy atoms or the final generated molecule. Chirality-aware
matching runs inside the existing compatibility worker, including parsing and all
record batches, under its separate compatibility-query time/memory bounds.

Multiple matches are returned up to `limit`. Ordering is by original fragment-row
ID, and pagination applies **after filtering**. Different memberships with the same
capped molecule remain distinct. `total_compatible` retains its original unfiltered
CReM meaning; `total_matching` counts SMARTS matches. `fragment_filter` records the
pattern, representation, chirality policy and `unmatchable_fragments` count for
missing/invalid capped structures. An empty matching page does not mean there are
no other CReM-compatible fragments. Truncation reflects the filtered result count.

Omitting the pattern (or using null) preserves the previous response shape and
behavior. Patterns are 1–512 characters; malformed patterns fail before compatibility
enumeration. Do not put `fragment_smarts` inside `parameters`: it is a read-only
selection filter, not a CReM generation parameter or final-product constraint.
Returned IDs retain their original compatibility context and generation still
revalidates them independently. This query creates no candidates and spends no
docking budget. It does not change the earlier exhaustive compatibility enumeration
or promise to make a broad CReM query faster; all existing safeguards remain active.
