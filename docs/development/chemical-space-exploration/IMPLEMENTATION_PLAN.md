# Adaptive chemical-space exploration implementation plan

M1 approved with the clarifications below. The implementation branch starts at `35f981f4694b16255f9c274bf1077dde80feb58e` on master. See [Specification](SPECIFICATION.md) for requirements and [Progress](PROGRESS.md) for validation evidence and decisions. Implementation and validation are local.

## Repository findings and reuse

| Area | Existing implementation | Proposed extension |
|---|---|---|
| Configuration | Frozen `RunConfig`, YAML/CLI option mapping, serialized `run_metadata.config_json`, explicit resume compatibility checks | One normalized strategy object used at CLI, isolated and trusted service initialization boundaries. |
| Phase state | `RunRepository.start_iteration` uses a write transaction and freezes raw incumbent, successful-generated count and remaining budget | Store the phase decision in that transaction. Final observations and the single completed snapshot are overwritten or unavailable at start. |
| Recovery | Authoritative open iteration, candidate tokens, checkpoint, completed handoff and targeted resume/rollover prompts | Surface a compact phase summary from authoritative state. Add an authoritative reference to newly produced handoffs/checkpoints within their existing bounds. |
| Seed choice | Bounded seed query and sampling, direct verified identity lookup, exact membership validation, seed rationale and seed docking | Conditional guidance only. Reuse all five seed tools and existing provenance. |
| CReM | Pinned immutable wrapper, effective parameter resolution, parsed-input atom indices, spawned compatible-query worker with time/death/memory handling | New bounded count job using those paths, with operation-specific geometry-free preparation matching the pinned iterator. |
| Diagnostics | Read-only snapshot, whole generation-iteration groups including live outcomes, score direction, frozen baseline, scaffolds, primary-root lineage, repeated directions, 8 KiB response cap | Add optional structural metrics and phase summaries. Reuse `progress.py`, chemistry helpers and `transformation_export.py`. |
| Isolation | Typed RPC allowlist, central session and rollover authorization, scrub-safe provider forwarding, isolated workers and sealed inputs | Register one read-only tool and extend the existing authorized iteration mutation. Existing provider launch and security policy apply. |

## Configuration and authoritative decisions

- Proposed YAML `search_strategy: {mode: original|auto|scheduled, transformation_potential: false, exploration_fraction: 0.8}`. Missing object/keys default to original and potential off. The fraction is required for scheduled and forbidden otherwise. Reject unknown keys, booleans as fractions, and nonfinite or out-of-range numbers. Allow potential on independently, including an original-guidance ablation arm. Add a whole-object JSON CLI option only through existing mapping conventions. A saved run compares normalized strategy when configuration is provided on resume; absence inherits the saved setting.
- Expose effective settings and compact phase data in authoritative inspection for experimental runs. Preserve the unconfigured original prompt and response shape. Document the example with ten seeds and 1,000 successful generated dockings.
- Treat one optimization iteration as one decision cycle. Extend `start_iteration` with a bounded `phase_decision` object: `phase` (required for auto), short nonblank `reason`, optional bounded typed `evidence` entries. Scheduled mode derives its phase in the transaction; reject a supplied conflicting phase. Use central mutation validation and require a decision at iteration start only in auto/scheduled modes. Original with potential enabled has no phase requirement.
- Use `floor(Decimal(str(fraction)) * max_successful_dockings)` for the exploration boundary. Compare the existing successful-generated budget count with that boundary when starting an iteration. For an active iteration retain its recorded phase. Show a separate next-iteration recommendation when useful; at exhausted budget indicate no next decision. Failed, duplicate or initial-seed evaluations do not advance the counter. A crossing batch and the rest of its iteration retain their producing phase. Record the boundary and compare frozen and current/final successful counts to show crossing/overshoot. Preserve submitted candidates, docking, and stopping rules.
- Keep auto entirely agent-controlled in both directions, including the first decision. Verify tests that the service never chooses an auto phase based on budget, score or stagnation. Phase guidance has no quotas, size limits or operation restrictions.
- Proposed persistence is one optional `agent_iteration_phase_decisions` row per iteration, keyed to the existing iteration. Initialize the table only for new auto/scheduled runs. Store phase, previous phase/change, reason and bounded evidence. Read strategy mode and frozen budget from the existing metadata and iteration rows to avoid duplicate counters. A missing decision in a phase-tracked run is an invariant error. No table backfill for historical databases. During foundation work verify schema/version conventions support this extension and opt for a narrowly versioned migration only if required.
- A failure before commit rolls back both rows; a retry after commit reads/continues the existing iteration under the normal incomplete-iteration rule. Recovery loads the decision by iteration ID, even if there is no checkpoint. Checkpoints and handoff hashes and immutability remain enforced. Add the phase reference to new payloads; direct authoritative inspection covers older payload shapes. Preserve pinned source/protocol checks. Legacy databases and live runs continue with their pinned runtime where source drift checks require it.

## Transformation potential tool

Initial interface is `get_transformation_potential(operation, radius, molecule_id | smiles, parameters?, replace_ids?)`. Require exactly one molecule reference and one operation/radius per call. Use the existing identity lookup and exact stored CReM input SMILES. Reuse existing atom preparation and parsed-input site conventions. Reject invalid or ambiguous identifiers, inconsistent parameters, unsupported operations and disabled queries clearly. Existing read-only inspection and seed membership rules remain in effect. V1 counts grow and mutate. Public link enumeration exists, but production site/protection/distance parity needs separate verification. The pinned public iterator offers no make-cycle enumeration.

Use `crem_sqlite.crem.get_replacements` with the validated sealed DB path and resolved set/radius/parameters. Grow mirrors production hydrogen addition, protection mapping, empty source core and min/max atom increment. Mutate mirrors production parsed molecule, selected-site protection including relevant explicit H, default source size and cycle settings. Review the effective argument mapping against the exact pinned generation functions; disclose generation-only filters that cannot apply to unassembled structures. Exclude sampling controls or callbacks from the public tool. Preserve explicitly supported fragment property parameters.

Count one **replacement occurrence** per item yielded by the unsampled public iterator. In commit `bd6d83a3befc3f94e979ce9bcb96c11ed3f82c48`, this is a compatible replacement row in a context/fragmentation pass, excluding equal source and replacement cores. Repeated rows or cores across contexts count again. Row frequency is occurrence metadata, not a multiplier. The iterator exposes neither a stable radius-row identity nor a reliable independent site ID. Return no distinct-row count or site count until it can be derived faithfully. Existing `query_compatible_fragments.total_compatible` counts a union of radius-row IDs before same-core exclusion, so compare numeric results only on a documented shared semantic subset. Never aggregate overlapping operating ranges as if disjoint. No assembled products, deduplication of products, effective branching factor or product property pass counts.

Return identity, heavy atoms, operation, radius, effective parameters and site scope, observed count or null, complete flag, status and counting definition. Use a service-side occurrence cap with a one-item lookahead, so exactly-at-cap exhaustion can be complete. When an extra item is observed report a lower bound and truncated status. Timeout or memory loss returns null unless a reliable observed lower bound is available. Distinguish exact zero from unavailable. Close the iterator and kill/reap the worker on timeout or disconnect as appropriate. The iterator internally materializes context lists, row IDs and fetches, so a yield cap alone cannot bound memory. Use existing spawn, timeout and address-space limits plus existing request/output bounds. The service holds a per-run lock during the read, so measure lock-hold wall time and choose a dedicated bounded deadline within the existing worker limits. Test terminal pipe drain and cleanup on interruption. Choose the initial occurrence cap via fixture and local measurements before finalizing. No persistent cache initially.

Store compact evidence used by the agent as part of an authorized phase decision or the existing structured scientific state, with conditions, count status and limits. Keep the scientific read tool read-only. Seed-selection metrics can carry bounded evidence used before the first iteration, including verified membership row when needed. Existing provider and operator telemetry can supplement samples; all backend query observations are recorded in the dedicated operator journal specified below.

## Instructions, diagnostics and scientific evaluation

- Render an optional template fragment from authoritative strategy configuration. Include seed guidance, budget-conscious exploration and exploitation, and an evidence-based small-fragment score interpretation. The configured seed count remains authoritative. Reuse the chemical operation, candidate-token and seed workflows. Gate potential in both the manifest and service. Post-docking reconsideration feeds the next start decision. Continue the existing producing phase on resume. Mode and potential guidance are independent. Help the agent reuse its active phase on resume and rollover. Read bounded state instead of replaying full transcripts.
- For each finite successful generated endpoint compare the exact stored CReM SMILES of its recorded primary parent and final child once, including multi-step and link products. Report secondary source IDs separately. Use signed heavy-atom delta, scaffold change (empty ringless distinct from unavailable), and Morgan bit fingerprint Tanimoto (proposed radius 3, 2048 bits, chirality off, matching the existing Modes branch convention). Invalid or unresolved provenance yields null and coverage counts. Report changed atoms as unavailable unless verified cross-product correspondence exists. Do not equate net atom count with changed atoms.
- Novelty is `1 - max(Tanimoto)` against eligible successful finite-scored seeds and earlier generation-iteration groups. Exclude same/future groups, pending/failed outcomes and invalid references. Disclose snapshot ordering, sample coverage, and label results from a deterministic bounded subset as observed upper bounds. Return null without comparators. Bound both query and reference sets, use bulk similarity helpers and local fingerprint reuse, and avoid a full pairwise matrix.
- Phase summaries report outcomes by the persisted producing phase. Use frozen pre-iteration incumbent and shared score direction/tolerance for gain and improvement, with coverage. Report distinct scaffolds per phase and first-seen generation groups, explicitly treating ties/shared scaffolds and nonadditive totals. Report primary-root concentration with unresolved counts. Keep existing scaffold and lineage diagnostics; phase labels never change rankings or budget. Omit optional size-normalized score initially.
- Preserve phase/rationale/evidence and producing-iteration joins for retrospective analysis. Use existing seed selections, transformation export, and provider usage. If a single analysis export is needed, append conditional phase fields or a versioned extension with existing join keys and original format compatibility.

## Ownership, sequence and acceptance

| Gate / work package | Owner and files | Depends on | Acceptance |
|---|---|---|---|
| M1 architecture | Lead, the three development documents | Five independent investigations | Design reviewed, boundaries/count definitions explicit, implementation approval pending. |
| Foundation | State owner: `config.py`, `cli_config.py`, `cli.py`, `schema.py`, `repository.py`; lead integrates shared `service.py`, `tool_api.py`, `server.py` | M1 approval | Round-trip and resume config, transactionally recorded phases and boundary tests, original compatibility. |
| Potential worker | CReM owner: `crem_adapter.py`, `crem_sqlite.py`, `crem_parameters.py` and dedicated tests | M1 approval and agreed interface; service registration after foundation | Exact fixtures, preparation parity, immutable access, no assembly, bounded runtime/memory. |
| Diagnostics | Diagnostics owner: `search_diagnostics.py`, targeted diagnostic/export tests and agreed export changes | Phase shape and fixtures; can prototype structural helpers in parallel after M1 | Correct comparison, null/coverage and attribution semantics within existing limits. |
| Guidance and recovery | Instructions owner: `autonomous.py`, templates and prompt tests; lead merges state/handoff hooks | Authoritative strategy/phase response contract | Original unchanged, toggle ablations correct, resume and rollover explain persisted phase and pending actions. |
| M2 component validation | Lead and independent verification | Foundation and components | Focused tests pass with documented deviations and unresolved integration issues. |
| M3 integration | Lead and independent final reviewer | M2 review | End-to-end local workflow, full available regression suite, security and resource checks, documented limits and reproduction commands. |

Use independent worktrees after approval where edits can converge cleanly. Lead owns shared interface registration and all edits to service dispatch and authoritative handoff assembly, which would otherwise be shared conflicts. Assign fixture and test files before changes. Record commits, deviations and evidence in `PROGRESS.md` at each milestone.

## Tests and performance gates

- Config/phase: legacy and fresh original, YAML/CLI/trusted initialization parity, all modes and independent potential toggle, strict inputs, fractions 0/1 and fractional rounding. Test only the authoritative budget counter, a crossing batch, failed work, transition in each direction, rollback, competing iteration requests, recovery on open and completed work, provider rollover and pinned resume.
- Potential: controlled radius/set tables with repeated rows in different contexts, self-core exclusion, zero/exact-cap/truncated counts, point/site filters and invalid inputs. Compare matching grow/mutate preparation and target ID resolution. Exercise unsupported link/cycle, timeout/reaping, memory failure and wrong DB/set/unsafe sidecars. Verify read-only concurrent access, unchanged scientific tables and docking budget, no product assembly and bounded responses.
- Diagnostics: stable fingerprint and primary-parent endpoint semantics for single-step, multi-step and linking; scaffold/ringless transitions; heavy-atom delta; unavailable atom mappings; unresolved identifiers; deterministic bounded novelty; phase attribution for earlier/future/pending results; score direction and large payload bounds. Preserve original behavior.
- Integration/security: actual typed calls, centralized capability enforcement on phase writes, unauthorized/retired/sibling/management cases, local checkpoint/rollover/restart, seed membership enforcement, no write surface from the count worker. Exercise token-mode forwarder and existing isolated dispatcher, without changing provider behavior. Verify source hashes, sealed CReM reads and SQLite integrity.
- M3 local workflow: scripted equivalent of the agent chooses and docks seeds, records exploration, reads counts, generates/docks, transitions to exploitation, resumes and finishes budget using the fixture docking backend. Run applicable CReM, tool, state, diagnostics, provider, SQLite, isolation and full regression suites and `git diff --check`; document skips. Where usable, run a bounded real-data smoke using the canonical DB without copying or modifying it. Some existing fixtures expect repo-local `v2.db`; use an explicit fixture path or verified disposable test checkout if needed. Benchmark end-to-end count wall time and peak memory for fragments and larger molecules, including cold worker startup, capped and complete results and comparable compatibility-count cases. Fixture/real-data smoke does not establish strategy efficacy.

## M1 implementation decisions

Store operator-only JSONL next to the authoritative run database, at `run.sqlite.transformation-potential.jsonl` in the normal isolated layout. Join started and finished events by query ID. A started event without a finish identifies incomplete coverage after interruption or a recording failure. Reserve two 16 KiB records before querying and refuse new queries explicitly when the file reaches its 64 MiB cap. File creation and append require a private regular file under trusted state storage. The agent receives query ID and result via the typed response. Annotate server-observed session and active iteration from authoritative state, leaving them null where unavailable. Analyze the JSONL separately from agent rationale. The matching run database supplies immutable DB identity. Preserve original-mode shapes when disabled.

Foundation owns configuration, phase SQL, and persistence. Lead integrates CLI/service/dispatcher/server. CReM owns the worker, diagnostics owns snapshot/metrics, and prompts owns provider-neutral templates and manifest. Exact authoritative phase and query interfaces below coordinate these edits.

- Strategy object keys: mode, exploration_fraction, transformation_potential.
- Phase input: phase_decision with phase, reason, evidence. Inspection exposes search_strategy and search_phase. Decision fields include phase, previous_phase, changed, reason, evidence, and the iteration's frozen counters.
- Query input: operation, radius, molecule_id or smiles, optional parameters and replace_ids. Worker accepts resolved exact SMILES; service resolves IDs and attaches telemetry and run context.
- Stop at M2 after component implementation and targeted tests. Full workflow validation and final integration signoff are M3.

## M2 interfaces available for review

Auto exploration experiment:

```yaml
max_successful_dockings: 1000
n_seeds: 10
search_strategy:
  mode: auto
  transformation_potential: true
```

For a scheduled split, set `mode: scheduled` and `exploration_fraction: 0.8`. For the potential-only ablation, set `mode: original` and enable `transformation_potential`. Omit the block for the historical baseline.

Example grow request: `{"operation":"grow","radius":3,"molecule_id":"seed-01","replace_ids":[0]}`. Use a radius and atom ID allowed in the actual run. During seed browsing, supply `smiles` in place of `molecule_id`. The result includes `query_id`, `occurrence_count`, `complete`, `truncated`, `status`, and effective limits and conditions. Initial ceilings are 50,000 occurrences, 15 seconds per worker invocation, and 4096 MiB address space, reduced by existing run query settings where applicable. Address space includes mappings and differs from RSS.

Start an auto iteration with `{"phase_decision":{"phase":"EXPLORATION","reason":"Compare promising seed lineages","evidence":[{"query_id":"example-id"}]}}`. The scheduled mode computes the phase and accepts a reason without a phase. The authoritative run state exposes the latest recorded decision, active phase and scheduled recommendation where applicable, realized allocation, and crossing/overshoot.

Operator coverage is read from the JSONL journal. Join completed results by query ID and flag unmatched starts or a malformed trailing line as incomplete coverage. A full or unavailable journal prevents further queries with an explicit error. Session attribution is present where the supplied capability matches the current authoritative session; calls without verifiable attribution retain null. The last iteration ID can be reported between iterations while active phase and iteration remain null. Journal flushes protect against normal process interruption; durability across sudden storage or host loss has not been validated.

## M3 integration decisions

The managed RPC now requires the active provider's capability for the
resource-consuming potential tool while keeping its scientific read-only
classification. Standalone operator calls and unmanaged local RPC retain
their existing path. Journal startup refuses a partial trailing record and
preserves interrupted complete starts for coverage analysis. The public
[experiment and collection guide](../../chemical-space-exploration.md)
documents the five arms, requested and realized allocation, and recovery of
journal coverage. Final results and the local provider prerequisite are in
[Progress](PROGRESS.md).
