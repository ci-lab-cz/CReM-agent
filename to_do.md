# Current unresolved work

Audited: 2026-09-02

This file tracks confirmed bugs, unresolved design/integrity issues, performance
limitations, and useful missing capabilities in the current implementation. It does
not reopen items that have already been fixed. Priorities reflect correctness and
experimental integrity before convenience or reproducibility.

## P0 — fix before a production docking campaign

### 2. Respect `--ncpu` as a hard total CPU budget

**Problem:** `allocate_docking_cpus()` deliberately adds one to parallelism. With 20
CPUs it can request 21 parallel workers; with five molecules it can request six
workers at four CPUs per complex. This conflicts with the specification that `--ncpu`
is the total allocation and must not be oversubscribed. Parallelism is also not capped
by the number of molecules.

**Minimal fix:** Recheck EasyDock 1.3.1 worker semantics, then cap both process count
and per-complex allocation so the effective total never exceeds `ncpu` and no more
workers than molecules are created. Retain explicit backend exceptions only where the
backend genuinely requires them.

**Risks/tradeoffs:** Changing the inherited CReM-opt/EasyDock scheduling formula may
affect throughput. Benchmark representative batch sizes and backends.

**Validation:** Resource-allocation tests for 0, 1, 2, 5, and 20 molecules; small CPU
budgets; GPU backends; and an assertion that the computed allocation never
oversubscribes.

### 3. Make docking iteration counters interruption-safe and idempotent

**Problem:** Molecule results are persisted as they arrive, but
`number_docking_successful` and `number_docking_failed` are incremented only after the
entire adapter loop finishes. If docking raises after some completed molecules, their
rows are correct but the iteration counters remain stale. Retrying can then produce
statistics that disagree with `mols`.

**Minimal fix:** Treat `mols` as authoritative. Recompute the two counters from terminal
rows for the iteration after each persisted result or whenever state is inspected or
the iteration is finished. Avoid additive batch-local updates.

**Risks/tradeoffs:** Per-result aggregate queries add small SQLite overhead. A single
indexed count or a final reconciliation plus exception-path reconciliation should be
benchmarked.

**Validation:** Interrupt after N of M successes/failures, resume, interrupt again,
finish, and verify counters exactly equal persisted terminal rows without double
counting.

### 4. Do not swallow external docking interruption

**Problem:** `EasyDockAdapter.dock()` catches `KeyboardInterrupt` and `SystemExit`,
yields transient results for unreturned molecules, and then exits normally. The caller
can therefore interpret an externally interrupted docking call as a completed call.

**Minimal fix:** Leave unreturned rows `PENDING`, reconcile statistics, clean up the
temporary config, and re-raise the original interruption. Do not manufacture terminal
failures.

**Risks/tradeoffs:** Generator cleanup and exception propagation must preserve already
yielded results and always delete the temporary YAML.

**Validation:** Inject `KeyboardInterrupt` after several yields; verify completed rows
survive, remaining rows stay `PENDING`, counters reconcile, temporary files disappear,
and the interruption reaches the caller.

### 4b. Sanitize dependency provenance before storing it

**Problem:** `dependency_provenance()` and `environment_inventory()` persist raw PEP
610 `direct_url.json` content. Git/package URLs can contain embedded usernames,
passwords, access tokens, signed query parameters, or sensitive local paths. This
conflicts with the requirement never to capture credentials in metadata or snapshots.

**Minimal fix:** Normalize provenance through one sanitizer that strips URL userinfo,
sensitive query/fragment fields, and other credential patterns before any DB write or
CLI output. Retain package name, version, VCS type, requested revision, and commit ID.

**Risks/tradeoffs:** Do not redact the commit hash or enough origin information to make
the ProLIF-master check meaningless. Local paths may be scientifically relevant but
should be explicitly classified and optionally hashed.

**Validation:** Fixtures for HTTPS tokens, SSH URLs, signed queries, local editable
installs, malformed `direct_url.json`, and the real ProLIF master metadata. Assert the
database and CLI output contain none of the injected secrets.

## P1 — correctness and restart work

### 5. Make initialization recoverable/atomic

**Problem:** `initialize_run()` creates/migrates the output DB before the metadata,
archived inputs, and optional seeds are fully initialized. A later failure leaves a
non-empty DB, and the next initialization refuses it as an existing run. Seed
insertion is also outside the metadata transaction.

**Minimal fix:** Build the new run in a temporary sibling database, validate and insert
all initialization state, then atomically rename it to the requested output path; or
persist an explicit initialization state with a supported recovery path.

**Risks/tradeoffs:** Atomic rename requires the temporary DB to be on the same
filesystem. SQLite sidecar files and cleanup after failure must be handled carefully.

**Validation:** Fault injection after migration, metadata insertion, input archival,
and each seed stage; no unusable target DB may remain, and retry must succeed.

### 6. Restore archived docking inputs instead of requiring original paths

**Problem:** Isolated production initialization now copies docking/target inputs into
the service-owned run directory and production analysis resolves those copies. However,
same-user `initialize_run` still stores and later requires `original_path`. Moving a
development run or losing the original YAML/receptor/script makes direct-library resume
fail even though the bytes were archived.

**Minimal fix:** Materialize archived inputs into a run-owned restoration directory
with verified hashes and rewrite referenced paths to restored files. Use those paths
for docking and target analysis. Preserve original paths only as provenance.

**Risks/tradeoffs:** Executable files need safe permissions; arbitrary archived scripts
must not be executed without the same trust boundary as the original configuration.
Large receptor files duplicate storage.

**Validation:** Initialize, remove or relocate every original input, resume, and run a
mock/real docking preparation using only restored files. Verify hash failures remain
fatal.

### 7. Handle regeneration of a consumed candidate token explicitly

**Problem:** Candidate tokens are deterministic hashes and insertion uses
`ON CONFLICT DO NOTHING`. Reapplying an identical path after its token was consumed
returns the same apparently usable token, but `submit_for_docking()` then reports it as
unknown/already consumed.

**Minimal fix:** On token conflict, read its state. Return the existing unconsumed token,
or return an explicit `already_consumed`/`final_mol_id` result (or raise
`DuplicateMoleculeError`) for a consumed token.

**Risks/tradeoffs:** Preserve idempotent recovery when a client repeats a request after
losing the response.

**Validation:** Repeat path application before consumption, after successful
consumption, after docking failure, and across restart.

### 8. Validate ProLIF behavior, not only installation provenance

**Problem:** Tests prove that ProLIF came from GitHub `master`, but do not exercise the
contact-detection correction that motivated this requirement. A future upstream change
or incompatible RDKit/MDAnalysis combination could pass the provenance test while
reintroducing the backbone-NH acceptor error.

**Minimal fix:** Add a small pinned protein–ligand fixture that contains the relevant
backbone NH geometry and assert it is not classified as a hydrogen-bond acceptor. Also
test at least one positive contact.

**Risks/tradeoffs:** Geometry-sensitive tests can be brittle; use a minimal explicit
fixture and assert chemically essential behavior rather than a large full fingerprint.

**Validation:** Run against the installed ProLIF master commit and demonstrate that a
released version containing the old bug would fail the regression fixture.

### 9. Add a real MolGpKa SIF protonation smoke test

**Problem:** Current protonation tests cover path resolution and hashing, while docking
tests mock EasyDock. They do not prove that
`--protonation /home/nikonena/projects/gencrem/molgpka.sif` is passed through EasyDock
1.3.1 successfully and produces usable protonated ligand data.

**Minimal fix:** Add an opt-in integration test using a tiny ligand and the configured
SIF. Verify EasyDock invocation, successful protonated structure persistence, and clear
failure when Apptainer/Singularity or the image is unavailable.

**Risks/tradeoffs:** Container tests are slower and environment-specific, so keep them
separate from unit tests and skip with an explicit reason when the external image is
not present.

**Validation:** Run the marked integration test in the intended production environment.

### 10. Decide and enforce iteration ownership for analysis/environment records

**Problem:** Hypotheses, shortlists, and candidates reject completed iterations, but
`analyze_interactions()` and `record_environment_snapshot()` can attach rows to a
completed iteration. This makes iteration history semantics inconsistent.

**Minimal fix:** If an `iteration` is provided, require it to be open. Permit post-hoc
work with `iteration=NULL` and optionally add an explicit `posthoc_for_iteration_id`
field rather than mutating the closed iteration record.

**Risks/tradeoffs:** Scientists may legitimately analyze completed iterations; do not
block that use case—represent it explicitly as post-hoc.

**Validation:** Open, completed, failed, stopped-run, and `NULL` iteration cases.

### 10a. Repair databases already affected by the old docking-status migration

**Problem:** Scored `PENDING` rows are repaired only when `docking_status` is added in
the current call. A DB already touched by the earlier buggy migration has the column,
so its scored rows remain `PENDING` forever. The current legacy test only covers adding
the column for the first time.

**Minimal fix:** Apply the scored-row repair as a specific versioned migration selected
from `schema_migrations`, not from column absence. Preserve genuine existing `FAILED`
rows.

**Risks/tradeoffs:** Do not convert deliberately pending rows whose score was populated
by an incomplete current workflow without defining that state. Scope the repair to the
known affected schema versions.

**Validation:** Build a version-4/previously-buggy agent DB with scored `PENDING`,
unscored `PENDING`, and scored/unscored `FAILED` rows; migrate to current and verify
only the intended rows change.

### 10d. Reconcile shortlist statistics with stored shortlist rows

**Problem:** `record_shortlist()` upserts the supplied candidates but never removes
older candidates from the same iteration, while `number_shortlisted` is set to the
length of only the latest call. Stored rows and the reported counter can diverge.

**Minimal fix:** Define whether a call replaces the iteration shortlist or incrementally
updates it. For replacement semantics, delete rows absent from the new set in the same
transaction. For incremental semantics, derive the counter with `COUNT(*)` after the
upsert.

**Risks/tradeoffs:** Replacement can discard useful prior agent history; incremental
semantics may exceed `store_shortlist`. Preserve historical versions separately if
history is required.

**Validation:** Repeated calls with overlapping, smaller, larger, and empty lists;
restart and concurrency; stored row count must equal the authoritative statistic.

### 10e. Make rejection counters authoritative without double counting

**Problem:** Duplicate and physicochemical counters avoid double counting, but they are
updated only when optional helper tools are called. A duplicate discovered directly by
`submit_for_docking()` is logged as an `agent_rejections` row without incrementing
`duplicate_count`; equivalent undercounting is possible when the agent bypasses the
optional filtering helper.

**Minimal fix:** Derive counters from authoritative rejection/event rows, or create one
idempotent event-recording function used by helpers and submission. Give each rejected
candidate/action a stable event identity so repeated reports cannot increment twice.

**Risks/tradeoffs:** A molecule can be examined in multiple genuinely distinct agent
actions; define whether counters count unique molecules, attempted actions, or events.

**Validation:** Direct submission duplicate, helper-then-submission duplicate, repeated
same event, distinct hypotheses for the same molecule, and direct terminal filter
failure.

### 10f. Return structured JSON for common CLI failures

**Problem:** CLI error handling catches `AgentToolError`, `ValueError`, and `KeyError`,
but common malformed-call `TypeError`, `sqlite3.Error`, `OSError`, and filesystem
failures can escape as tracebacks instead of the documented structured JSON response.

**Minimal fix:** Translate expected boundary errors into a structured error envelope
without hiding programming defects. Catch narrow exceptions at parsing, filesystem,
and database boundaries rather than one blanket `Exception` in `main()`.

**Risks/tradeoffs:** Overbroad catching can conceal bugs and make debugging difficult.
Include an error category and safe context, never secrets or full environment dumps.

**Validation:** Missing/extra JSON fields, wrong types, locked/corrupt DB, missing input
file, permission error, and an intentionally injected programming error that must still
surface during tests.

### 10g. Make generation/action statistics automatic rather than optional

**Problem:** CLI generation counters are updated only when the caller supplies an
optional `iteration` field. Direct `CReMDatabase`/`AgentService` use, or CLI calls that
omit it, can perform substantial generation without any authoritative event or
counter. Repeating a page can also increment returned-candidate counts again without a
stable event identity.

**Minimal fix:** Record immutable generation events at the service boundary with a
stable request/action ID, iteration or explicit `posthoc` scope, returned count,
truncation/page data, and transformation-step count. Derive iteration totals from
those events. Keep low-level standalone CReM inspection possible, but do not present
its activity as part of an iteration unless recorded explicitly.

**Risks/tradeoffs:** Logging every exploratory page can grow the DB and may be unwanted
for post-hoc analysis. Provide explicit run-scoped versus untracked/post-hoc modes and
bounded payloads without making the framework choose chemistry.

**Validation:** CLI with/without iteration, direct service calls, repeated request IDs,
repeated pages, restart, discarded candidates, and selected multistep paths.

### 10h. Test migration compatibility with composite stereo IDs

**Problem:** The base EasyDock-style schema has primary key `(id, stereo_id)`, but the
migration creates a unique index on `mols(id)` so agent foreign keys can reference only
`id`. A legitimate existing DB containing more than one stereo row for the same ID
would fail migration or have ambiguous lineage semantics.

**Minimal fix:** Inspect actual CReM-opt/EasyDock 1.3.1 databases and define the
supported invariant. If repeated IDs are legitimate, reference a unique row key or the
full composite key instead of forcing uniqueness. If they are intentionally
unsupported, fail preflight with a clear non-mutating compatibility error.

**Risks/tradeoffs:** Changing lineage foreign keys can require a schema migration and
must not alter the intentionally preserved `mols` column design without approval.

**Validation:** Existing DB fixtures with one stereo row, multiple stereo rows per ID,
and generated parent/action lineage; confirm migration either preserves them correctly
or rejects before any write.

### 10i. Stop treating every generic docking string argument as a path

**Problem:** For the generic backend, every relative string in `program_args` is
rewritten relative to the docking-config directory. Ordinary non-path values can be
silently changed into filesystem paths.

**Minimal fix:** Follow EasyDock 1.3.1's actual generic-config schema and resolve only
fields explicitly defined as paths. Preserve flags, enum values, templates, and other
literal strings.

**Risks/tradeoffs:** Existing configs may rely on the current broad rewriting by
accident. Compare behavior with EasyDock directly and document the supported schema.

**Validation:** Mixed path/non-path arguments, absolute and relative paths, executable
arguments, templates, numeric-looking strings, and a real generic-backend parser test.

## P2 — scalability and performance

### 11. Bound `query_compatible_fragments` before collecting every row ID

**Problem:** The tool collects all compatible fragment row IDs into a Python set, sorts
the entire set, and only then applies `offset`/`limit`. Broad sites in the large CReM DB
can consume excessive memory and time. The apparent paging is output paging, not query
paging.

**Minimal fix:** Implement bounded deterministic DB/CReM pagination or a resumable
cursor that does not materialize the complete compatible set. Report truncation and
the cursor explicitly. The tool must not rank or chemically select fragments.

**Risks/tradeoffs:** Compatibility can arise from multiple CReM contexts, so paging must
deduplicate without silently skipping rows. Avoid depending on unstable CReM private
functions unless the adapted code is isolated and tested against the pinned commit.

**Validation:** Compare all pages with exhaustive results on small fixtures, test
deduplication across contexts, and measure peak memory on a broad real query.

### 12. Avoid replaying all earlier products for deep product pages

**Problem:** Product `offset` paging reruns CReM generation from the beginning and
discards earlier products. Reading many pages has quadratic cumulative work and assumes
generation order remains stable during the paging session.

**Minimal fix:** Add a bounded server-side enumeration session/cursor, or document and
persist a generated page manifest for the agent to inspect. Keep selection agent-owned.

**Risks/tradeoffs:** Persisting full candidate spaces conflicts with the goal not to
store millions of transient molecules. Use bounded, expiring manifests.

**Validation:** Multi-page equivalence, restart/expiry behavior, memory limits, and a
benchmark over increasing offsets.

### 13. Improve deep seed-fragment paging

**Problem:** `seed_fragments()` repeatedly scans from row zero and doubles the scan
window to satisfy larger offsets after cross-radius deduplication. Deep exploration can
be increasingly expensive.

**Minimal fix:** Provide a cursor containing per-radius row positions and the bounded
deduplication state, or a run-local bounded catalog built once for agent inspection.

**Risks/tradeoffs:** A cursor must remain tied to the immutable CReM DB hash and selected
fragment set.

**Validation:** Page concatenation must equal a shallow exhaustive fixture with no
duplicates; benchmark deep pages on the real DB.

### 13a. Add a lifecycle for unconsumed candidate tokens

**Problem:** Every `apply_multistep_path` persists a full token/path, including
discarded exploratory candidates. Unconsumed tokens are never abandoned, expired, or
compacted. Unlimited exploration can therefore turn the token table into a persisted
combinatorial candidate space, contrary to the bounded-transient-storage goal.

**Minimal fix:** Add an explicit `abandon_candidate_token` operation and a safe cleanup
policy for unconsumed tokens. Preserve consumed tokens and every path linked to a
submitted molecule. Consider storing large abandoned path payloads as hashed external
artifacts only when the agent requests retention.

**Risks/tradeoffs:** Automatic expiry can break a long-running agent thought process or
restart. Prefer explicit abandonment plus configurable age/size warnings before any
automatic cleanup.

**Validation:** Abandon, reuse rejection, extension of active tokens, restart, cleanup
during an open iteration, and proof that consumed/submitted provenance is never
deleted.

### 13b. Bound read-query result sizes consistently

**Problem:** Some read APIs, notably `best_molecules()`, accept unvalidated limits;
SQLite treats a negative limit as effectively unlimited. An accidental or malformed
agent request can dump a large result set into memory/model context.

**Minimal fix:** Apply explicit positive upper bounds and paging metadata to every
agent-facing list query. The bound limits transport/context size only and must not
rank, filter, or select chemistry beyond the caller's explicit query.

**Risks/tradeoffs:** Expert agents may need large exports. Provide a separate file/artifact
export path rather than returning huge JSON responses.

**Validation:** Negative, zero, excessive, boundary, and paged limits for every list
tool; ensure deterministic page concatenation.

## P3 — useful freedom-oriented capabilities

### 15. Add an ambiguity-preserving pose-to-SMILES atom mapper

**Missing capability:** Pose/ProLIF atom indices can differ from the exact SMILES atom
indices expected by CReM. The agent can implement mapping itself, but a reusable
read-only validator would reduce accidental wrong-site actions.

**Minimal implementation:** Return every chemically valid mapping (or equivalence
classes) between the stored pose and stored canonical SMILES, including chirality and
bond checks. Report symmetry ambiguity; never choose one mapping for the agent.

**Risks/tradeoffs:** Symmetric molecules can have many mappings. Bound results and
return equivalence classes rather than silently selecting the first match.

**Validation:** Unique mapping, symmetric ambiguity, changed protonation/hydrogen count,
stereochemistry mismatch, and ProLIF ligand-atom metadata transfer.

### 16. Document and test custom inspector freedom explicitly

**Missing capability/documentation:** The current code permits the agent to bypass
`inspect_atoms` and generate valid CReM atom IDs using its own RDKit, ProLIF,
MDAnalysis, or custom scripts, but this is not stated as an explicit interface
guarantee or tested.

**Minimal implementation:** Document that built-in analysis helpers are optional and
that only the submitted action is validated. Add a test showing an operation succeeds
with valid explicit atom IDs without any prior `inspect_atoms` or ProLIF call.

**Risks/tradeoffs:** Make clear that atom IDs must use the exact parsed input-SMILES
basis; freedom does not authorize manual molecule injection or incompatible fragments.

**Validation:** Execute a valid CReM operation directly from explicit IDs and verify no
analysis-call prerequisite exists.

## P3 — migration and drift hardening

### 17. Add ordered version-specific migration steps

**Issue:** Separate from the non-atomic transaction bug in item 4a, upgrades are
implemented as one current-schema repair function plus one version marker. There are
no ordered per-version functions, which is also why databases affected by an earlier
bug cannot be targeted reliably.

**Minimal fix:** Introduce ordered `vN_to_vN+1` migrations executed from the recorded
version, with each version applied atomically. Retain compatibility repair for legacy
CReM-opt databases with no version marker.

**Risks/tradeoffs:** Do not rewrite or remove the intentionally preserved `mols`
schema. Migration code must remain safe for large databases and avoid table copies
where possible.

**Validation:** Fixtures for unversioned CReM-opt, every prior agent schema version,
mid-migration injected failure/rollback, repeated migration, and preservation of
existing `FAILED` states.

### 18. Detect tool/dependency drift on resume

**Issue:** Real docking now strictly verifies a per-run frozen protocol manifest,
including docking inputs, executable/container, source, RDKit, EasyDock, Meeko, Vina,
and Gemmi. Resume still does not report drift in non-docking search dependencies such
as CReM or optional analysis packages. Search semantics can therefore change silently
between iterations even though docking semantics cannot.

**Minimal fix:** Report source/dependency drift prominently on every resume. Given the
lower reproducibility priority, make strict failure configurable; input hashes and
database/provenance invariants should remain mandatory.

**Risks/tradeoffs:** A hard failure would obstruct intentional bug fixes during a run.
Prefer a recorded acknowledgement workflow if drift is allowed.

**Validation:** Retain the strict docking tests; additionally test changed CReM,
ProLIF, and unrelated packages under strict and acknowledged-resume modes.

### 18a. Do not hash the 44 GB CReM DB on every CLI call

**Issue:** Every `crem-agent call` invokes `AgentService.resume()`, which recomputes the
complete CReM DB SHA-256 before dispatch. With the supplied ~44 GB database this can
dominate every small inspection/action with minutes of I/O and repeatedly evict useful
filesystem cache. Large protonation images and other inputs are also rehashed.

**Minimal fix:** Separate a strict verification operation from cheap per-call checks.
Persist size/mtime/inode (or a platform file identity) alongside the initialization
hash, use those for normal calls, and recompute the full hash at explicit resume/run
boundaries or when identity changes. A long-lived local service can verify once per
session.

**Risks/tradeoffs:** Metadata-only checks cannot detect in-place modification that
preserves timestamps/size. Keep an explicit strict hash mode and immutable/read-only
input permissions; the trust-boundary fix in item 0 makes caching safer.

**Validation:** Measure consecutive CLI latency and bytes read; changed size/mtime,
replaced inode, in-place mutation, strict verification, and a long-lived service
restart.

### 18b. Do not rerun write migrations on every read-only CLI call

**Issue:** `AgentService.resume()` calls `migrate()` for every tool invocation,
including read-only inspection. This repeatedly executes DDL/index checks, takes a
write transaction/WAL activity, and amplifies the current migration atomicity risk. It
can also block concurrent read/analysis work unnecessarily.

**Minimal fix:** Read the schema version first through a read-only connection. Run
migrations only when the recorded version is absent/older, under an explicit exclusive
migration path. Normal calls should open the DB without schema writes.

**Risks/tradeoffs:** Legacy unversioned DB detection must remain reliable, and two
processes must not race to migrate simultaneously.

**Validation:** Trace SQLite writes/locks for repeated read calls, concurrent resume,
current-version DB, unversioned legacy DB, and an interrupted older-version migration.

### 18c. Add authoritative DB integrity checks at controlled boundaries

**Issue:** Resume verifies external input hashes but does not systematically check
SQLite integrity, foreign-key violations, orphaned candidate actions/tokens, or
cross-table state invariants. Corruption or manual edits can survive until a later
operation fails in a less diagnosable way.

**Minimal fix:** Add a `validate_run_integrity` operation using bounded/appropriate
SQLite integrity checks plus project invariants. Run cheap checks at session resume and
full checks explicitly or before finalization/backups, not on every small tool call.

**Risks/tradeoffs:** Full `integrity_check` and invariant scans can be expensive. Avoid
repairing automatically; report exact violations and require an explicit migration or
recovery action.

**Validation:** Corrupt/orphan fixtures for molecules, actions, hypotheses, consumed
tokens, iteration counters, terminal statuses, duplicate SMILES, and foreign keys;
clean large DB performance benchmark.

## Verification gaps for the complete workflow

### 19. Add an end-to-end restart experiment

Run a small real workflow through initialization, seed selection, seed docking,
multiple agent-chosen CReM steps (including a filtered transient), explicit product and
stereo selection, interrupted docking, process restart, continued docking, analysis,
iteration completion, and stop. Verify provenance, counters, budget, diversity status,
token consumption, restored inputs, and final DB consistency.

This should be a marked integration test with a small docking budget, not part of the
fast unit suite.

### 20. Add invariant/property tests around state transitions

Generate valid and invalid sequences of iteration, token, submission, docking, restart,
completion, and stop operations. Assert that successful docking count never exceeds
budget, terminal molecules never return to `PENDING`, consumed tokens are never reused,
closed iterations do not accept search logs, and every generated `mols` row has exactly
one matching provenance action.

## Confirmed exclusions (already fixed or intentionally unchanged)

- Candidate submission replays server-issued provenance and repository insertion
  cannot bypass the token or final filter.
- Intermediates may violate property limits; only chemically valid single-component
  structure is required until final submission.
- A newly encountered legacy DB gets scored rows backfilled to `SUCCESS` without
  overwriting existing `FAILED` rows; repair of already-affected agent DBs remains
  tracked in item 10a.
- Docking score presence defines success even when pose conversion is unavailable.
- Docking results are persisted as EasyDock yields them.
- Site choice, product choice, stereochemistry, fragments, ranking, and analysis policy
  are agent-owned; built-in analysis is optional.
- Transformation-step and generated-candidate statistics are separate, and duplicate
  and physicochemical rejection counters have one update path.
- The existing `mols` column design remains intentionally unchanged, per user
  direction.
- ProLIF remains hard-pinned to GitHub `master` and that installation source is tested.
- [EasyDock 1.3.1](https://pypi.org/project/easydock/) is the latest PyPI release as
  of this audit and remains pinned.
- The repository remains subscription-session-only and has no hosted-LLM API-token
  path.
