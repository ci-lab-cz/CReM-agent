# Current unresolved work

Audited: 2026-09-02

TODO entries updated: 2026-10-03. `Added` is the date entered in this backlog;
historical dates use the earliest surviving Git record. Entries marked `first
tracked; original date unknown` were restored after the file was untracked and
cannot be dated more precisely. Historical statuses have not been re-audited.

This file tracks confirmed bugs, unresolved design/integrity issues, performance
limitations, and useful missing capabilities in the current implementation. It does
not reopen items that have already been fixed. Priorities reflect correctness and
experimental integrity before convenience or reproducibility.

## High priority: cluster CReM database startup and storage

**Added:** 2026-10-03.

- **Evidence:** concurrent campaign initialization on PBS compute nodes failed with
  `SQLITE_BUSY_RECOVERY` (261). The external 47 GB `v2.db` is in WAL mode on shared
  Ceph storage; later read-only probes succeeded. This supports transient recovery
  contention, without establishing corruption. SQLite WAL requires all database
  users to be on the same host, so successful retries alone do not validate this
  storage arrangement.
- **Immediate mitigation:** stagger startup and add bounded retries around the
  read-only CReM database open/schema inspection (`get_db_info`). Retry only
  `SQLITE_BUSY` and `SQLITE_BUSY_RECOVERY`, with jittered backoff and a total elapsed
  deadline (initial proposal: 90 seconds). Log retries and preserve the final
  exception and SQLite code. Do not retry the entire run initialization or mutations.
- **Durable fix:** after active campaigns finish, prepare a validated, frozen
  DELETE-journal database for shared read-only access, or stage consistent copies
  on node-local storage. Preserve source/content provenance. Do not copy only the
  base database while WAL may contain committed data, delete live sidecars, or
  bypass locking with `immutable=1` without a verified immutable snapshot.
- **Validation:** test transient recovery, finite retry exhaustion, and immediate
  propagation of other errors; then repeat concurrent startup/read checks across
  multiple compute nodes when the database is idle. Account for SQLite's own busy
  timeout in the total retry deadline. This is infrastructure work, not an agent
  scientific-instruction change.



## Deferred: legacy PLIF foreign-key schema

**Added:** 2026-10-03. **Status:** deferred by user; not blocking current agent runs.

- **Issue:** `plif_res.mols_rowid` references the implicit `mols(rowid)`, which is
  not a valid SQLite foreign-key target. Present since initial commit `92708b6`
  (2026-09-01); discovered during the MetaCentrum pilot review.
- **Current impact:** the agent does not write to this legacy table. The pilot
  completed 3 seed and 10 generated-molecule dockings. `quick_check` and foreign-key
  checks for the other 27 tables passed. Full `foreign_key_check` fails; legacy PLIF
  writes or parent operations that exercise this relationship may also fail.
- **Revisit when:** enabling legacy EasyDock PLIF persistence, requiring full
  foreign-key validation, or observing a related runtime error. No schema change
  or migration is needed for the current workflow while this remains deferred.
- **Candidate fix:** make `rowid` an explicit `INTEGER PRIMARY KEY`, retain
  `UNIQUE(id, stereo_id)`, and preserve all existing row IDs, data, indexes, and
  triggers in a transactional rebuild. An in-memory reproduction passed FK checks,
  PLIF joins, named-column EasyDock inserts, invalid-reference rejection, and
  rollback on existing orphan references.
- **Caveats/validation:** the extra visible column breaks EasyDock positional
  `insert_db(..., cols=None)` calls, whose helper suppresses the SQL error. Define
  insertion compatibility and test it before adopting the fix. Existing schema
  guards reject older versions, so provide an explicit, audited migration path;
  keep ordinary resume read-only and do not bypass immutable-source checks. Test
  populated legacy databases, preserved row IDs/column order, orphan rejection,
  rollback, migration version handling, and unchanged docking/analysis behavior.

## Remaining instruction suggestions

### Resume prompt: allow required rollover and checkpoint exits

**Added:** 2026-10-03. **Status:** proposed, not implemented.

Replace "continue until you call stop_run" with "continue until the run is terminal
or a required rollover or runner-requested checkpoint ends the turn." This aligns
`resume_prompt.md` with the contract's permitted exits. The checkpoint exception in
the main contract is already implemented and is not an open task.

### NO_VALID_ACTIONS: require defensible evidence rather than exhaustive proof

**Added:** 2026-10-03. **Status:** proposed, not implemented.

Replace the claim about the complete accessible search space with a defensible
conclusion that no scientifically credible, currently accessible action remains.
Keep the requirements for no pending candidates, documented breadth across
applicable parents/sites/operations/radii/query refinements, and continued search
when a reasonable branch remains. This avoids implying exhaustive proof or a
mandatory operation checklist.

### Operation guidance: consolidate repeated link/make_cycle paragraphs

**Added:** 2026-10-03. **Status:** proposed, not implemented.

Keep the four operation definitions and multi-step rules. Condense the repeated
paragraphs into one covering complementary docked motifs for `link`, a specific
preorganization/interaction hypothesis for `make_cycle`, inspected poses and valid
sites, no operation quotas, and site-specific failures as local negative evidence.
Retain scientifically justified growth within the configured endpoint limits.

## Informal questions and suggestions

**Added:** 2026-09-17 (first tracked; original date unknown). Historical notes below
may overlap implemented instructions; verify status before treating them as work.

it can dock less molecules, as much iterations as it wants but max - mol

does it use pharmacophores, qsar, crem methods

add to instructions to choose protein-compatible seeds

ready to use analysis enviroment?

tell to use link when 2 fragments seems to occupy, to try multistep etc

compactifing? how to ensure that the agent learnt over the course and has it available - reasoning which became kwnoldge, always revisit the log of revisitng, log with the most important findings/reasoning and after compact take a look on it
is it limited bt size? if yes, maybe to keep it optional as good-to-have, i dont want that in sake of size, we would loose improtant info

how much tokens was used

### Claude to_do:

Findings from the gpt-oss-120b local-LLM runs on 15-17 September 2026. Evidence for
all of these is in `crem-agent_test/crem-agent-lta4h-gptoss_70/RUN_ANALYSIS.md`,
with per-turn traces reproducible via `trace_run.py <state dir>`, and a standalone
write-up in `local_lllm_report.md`.

Resolved items have been removed from this list. **C14 is closed**: its premise was wrong — commit `8546ade` had already added the required field names to the bounded prompt, so the runs that showed repeated rediscovery were made *with* that prompt in place. Phase 2 on 17 September then passed its acceptance criteria, each field rediscovered at most once (`replace_ids` 1, `event_key` 1, `steps` 1, `primary_parent_id` 1). One run each side, so treat as provisional until Phase 11 variance data exists. **C0 and C13 were validated on 17 September by the `942d6a0` runs** (C0: retirement with a null handoff, context 5,655 -> 633; C13: checkpoint -> retire -> bounded continuation, context 19,827 -> 631, and `candidates_submitted=2 docked=2` with rollover enabled). One caveat carried forward: run `-b` recorded **4 hard-context refusals**, each recovered rather than wedging — watch whether that rate grows in a longer run. Their evidence is retained in
`RUN_ANALYSIS.md`: the `select_crem_seeds` field validation, the typed unknown-run
error and the absolute manifest path (validated by run `lta4h-gptoss-70-low-r3`,
which reached **seeds 10/10, docked 10/10, best score -7.900** — the first real
scientific output from any local model here), and the `0124d12` work — typed RPC
parameter validation, per-tool failure logging, the Python-only JSON-query contract
note, and the shared preflight constant (validated by run `lta4h-gptoss-70-low-r4`,
which recorded **zero failed tool calls in 142 requests** and showed the model
recovering unaided from a typed `ConfigurationError`), the candidate-token submission
flow from `cdf2c3c`/`bc53b6e` (validated by run `lta4h-gptoss-70-bc53b6e-nr2`:
`apply_multistep_path` with `product_index`, submit and dock ok, **11 molecules, 11
docked, 1 generated**), and the original byte-versus-token rollover projection from
`aa79dfc`/`88a7715` (the bounded continuation prompt works where it is reached; the
previous C0 fallback was validated by the `942d6a0` runs).

Numbering is left as-is rather than compacted, because `RUN_ANALYSIS.md` refers to
these items by label.

**C13b. [FIXED IN `7eb3aee`, REAL-RUN VALIDATION PENDING] A wedge state was still
reachable at the hard context cap.**

**Added:** 2026-09-17 (first tracked; original date unknown).

Run `lta4h-gptoss-70-394d12a-r2` (17 September, source `394d12a`) made the best
scientific progress of any local run — 3 iterations started, 2 candidates submitted,
best score improved -7.900 -> -8.400, with 4 retirements and 3 checkpoints working
correctly — and then wedged permanently from shell invocation 03 onward:

```text
StateError: local prompt projection exceeds the configured hard input capacity;
refusing to issue an oversized provider request

reason=hard-context-capacity observed_context_tokens=21352
projected_context_tokens=24810 threshold_tokens=24576
```

24 consecutive shell-invocation refusals (invocations 03-26),
`observed_context_tokens` constant at 21,352, counters frozen
at iterations 3, submitted 2, remaining 68/70.

**This is C13's failure mode from a different entry point.** Run 12 wedged at 18,877
before any science; this wedges at 21,352 after real work. The checkpoint-prompted path
that `942d6a0` and `394d12a` fixed is *not* the one failing: seven checkpoint/retire
events succeeded earlier in this same run.

**Why the existing guard does not help:** `394d12a`'s early return fires only when a
checkpoint already exists **for the current session**. Here the cap is reached without
that precondition, so there is nothing to retire against, and the session can neither
shrink its context nor retire.

**Minimal safe fix:** a plain unconditional retirement is not valid because the
service deliberately refuses to retire an open iteration without a continuation.
When even the checkpoint request cannot fit, create an audited recovery checkpoint for
the current session from authoritative SQLite state, carry forward the newest
previously persisted strategy when available, explicitly mark newer conversation-only
state incomplete, clear stale in-flight intent, and retire. Normal rollover must keep
requiring a model-authored checkpoint.

**Validation:** drive a run past 21,000 tokens of persisted context and assert one
refusal is followed by an audited recovery checkpoint, retirement, bounded continuation
and scientific progress. Assert no run can produce two consecutive
`hard-context-capacity` refusals with unchanged `observed_context_tokens`.

**Implementation:** `7eb3aee` adds the audited recovery checkpoint and preserves the
normal checkpoint requirement for every non-hard-cap retirement. Focused rollover tests
and the full suite pass; real-run validation remains required.

**Evidence:** `RUN_ANALYSIS.md` run 18; `output-394d12a-r2/run-invocation-03.log`
through `-26.log`.

**C15. `394d12a`'s early-return path is untested.**

**Added:** 2026-09-17 (first tracked; original date unknown).

The commit adds: when the current
iteration's checkpoint is already owned by the *current* session, retire immediately
instead of requesting another checkpoint. Its own comment notes that asking twice "can
deadlock at the hard input cap" — the C13 failure generalised.

Phase 1 (17 September, run `lta4h-gptoss-70-394d12a-r1`) did not reach it. Every
checkpoint in that run was runner-prompted:

```text
16:39:46  PROMPT:CHECKPOINT
16:39:47  AGENT CALLS record_open_iteration_checkpoint
16:39:48  PROMPT:CONTINUATION
```

Two checkpoint prompts, two checkpoints, two prompted retirements — no checkpoint ever
pre-existed at a rollover boundary, so the guard never fired. Verdict **UNEXERCISED**,
not FAIL: the rest of Phase 1's twelve-point sequence passed and nothing regressed
(3 retirements, 3 bounded continuations, context 16,420->1,670 / 19,521->632 /
19,276->632, 0 hard-context events, `candidates_submitted=2 docked=2`).

**To exercise it** the agent must persist a checkpoint during an ordinary turn, before
the runner reaches the rollover boundary. Options: repeat with fresh run IDs until it
happens naturally, or construct a run that induces a voluntary mid-turn checkpoint. Do
not record `394d12a` as validated until this path is observed.

**Evidence:** `crem-agent_test/crem-agent-lta4h-gptoss_70/output-394d12a-r1/PHASE1_REPORT.md`.

**C9. [STRONGEST LEAD] The Harmony 500 tracks `response_format=json_schema`, and both
documented upstream triggers are excluded here.**

**Added:** 2026-09-17 (first tracked; original date unknown).

Controlled A/B on 16 September,
acn45, vLLM 0.29.0, gpt-oss-120b, effort=low, same server, same archived 8-turn
conversations, same sampling, the two arms interleaved request by request
(`capture_harmony_tokens.py`):

| arm | requests | HTTP 500s |
| --- | --- | --- |
| `response_format=json_schema` | 40 | **4 (10%)** |
| no `response_format` | 40 | **0** |

Fisher exact two-tailed p is about 0.12, so this arm comparison alone is suggestive
rather than conclusive and needs the ~1,000-request repeat. It is, however, exactly
the pattern in upstream vLLM issue #32791 (multi-turn GPT-OSS + JSON mode fails while
raw `/v1/completions` works), and 10% is far above the ~0.4% whole-population estimate
in C7 — structured output appears to concentrate the fault rather than cause it
uniformly.

**Both documented upstream triggers are ruled out in this deployment:**
- `ignore_eos` — absent from CReM-agent entirely (`grep -rn ignore_eos src/ tests/`
  is empty; the provider payload has exactly seven keys). Excludes vLLM #50690.
- speculative decoding — no `--speculative-config` in `start_vllm_gptoss.sh`.
  Excludes vLLM #37295.
- Harmony packaging collision — only `openai-harmony 0.0.8` is installed;
  `oss-harmony` is absent, and a single dist-info owns the `openai_harmony` module.
  No dual-distribution hazard.

**Exact capture resolved one occurrence.** The original regenerate-through-
`/v1/completions` experiment was invalid because it sampled a different stream. It was
replaced by pre-parser instrumentation during real agent traffic. The captured stream
contained `<|end|><|call|>`; replaying those exact token IDs failed in a fresh
`StreamableParser` at the same index. This excludes a parser-state bug for the captured
`200012` occurrence. It does not yet show whether the `200002` form shares the same
boundary or whether the source is the base model versus guided-decoding/grammar
handling.

**Next experiments, in order.** Do not run further short prompt-size probes; at a
sub-1% rate they cannot discriminate (see C4).

1. Keep exact-token capture enabled during real campaigns and capture a `200002`
   occurrence to determine whether all failures share the same shape.
2. Repeat the structured-output A/B at ~1,000 requests per arm for a conclusive rate.
3. Boring-baseline isolation: `--max-num-seqs 1 --no-enable-prefix-caching
   --no-async-scheduling --no-enable-chunked-prefill --enforce-eager`, then re-enable
   one feature at a time. **Note: the suggested `--tensor-parallel-size 2` will not
   fit on this hardware** — measured weights are 72.3 GiB against ~71 GiB usable on
   2x A100-40GB, so use TP=4 minimum for the isolation config.
4. Server-state test: one server for 2,000 consecutive requests versus 20 x 100 with a
   restart between, to test the burstiness/accumulated-state hypothesis.
5. Controlled `oss-harmony 0.0.11` A/B in a separate environment, with
   `openai-harmony` not installed alongside it. Treat as experimental, not a fix.

**Do not change CReM-agent's failure semantics.** A Harmony 500 must stay a provider
failure that terminates the session: no silent retry, no token stripping, no Harmony
repair, no free-text fallback, no re-issuing the scientific decision. Any of those
would mask the deployment instability. Deployment-side diagnostic logging is a
separate matter and is fine.

**Evidence:** `harmony_capture_patch.py`, `start_vllm_capture.sh`,
`harmony-captures-exact/`, and `RUN_ANALYSIS.md`.

**C4. The structured-output preflight cannot detect the Harmony 500, and prompt size
is NOT the reason.**

**Added:** 2026-09-17 (first tracked; original date unknown).

An earlier hypothesis here — that the gate fails because it
samples a ~135-token prompt rather than the real ~5,000-token contract prompt — was
**tested and refuted**. Controlled comparison at effort=low, 16 September 2026:

| system prompt | chars | failures |
| --- | --- | --- |
| short synthetic | 145 | **0 / 100** |
| real archived `AGENT_CONTRACT.md` | 20,244 | **0 / 100** |

The earlier 1/10 observation on the contract prompt was noise. Prompt size is ruled
out as the trigger.

What remains true, and is the actual problem: in this same session the preflight ran
**101 clean requests**, the run then died on a Harmony 500 within a few real
requests, and a further **200 probe requests** were clean. The failure is therefore
not a stationary per-request rate that more sampling of any prompt shape will catch —
it is bursty or conditional on something not yet identified.

**Multi-turn with real tool output — tested 16 September, inconclusive (not
refuted).** `probe_harmony_multiturn.py` replays a real archived 20-turn conversation
turn by turn, growing the message list exactly as the runner does, with the real
20,281-character contract as the system prompt: **0 failures in 120 requests**. That
does *not* clear the hypothesis. On the same server that day the observed rate was
about **1 failure in ~242 requests (0.4%)** — the run-6 500 — and at 0.4% a
120-request probe sees zero failures **62%** of the time. The probe was underpowered;
do not read it as evidence.

| assumed rate | n=100 | n=120 | n=1000 |
| --- | --- | --- | --- |
| 0.4% | 67% | 62% | 1.8% |
| 1% | 37% | 30% | ~0% |
| 5% | 0.6% | 0.2% | ~0% |

(probability of seeing *zero* failures)

Two consequences. First, **any future probe of this fault needs n in the high
hundreds or more** to say anything; earlier "0/36" and "0/100" results, including the
prompt-size comparison above, are similarly underpowered against a sub-1% rate and
should be re-read as "did not reproduce", not "ruled out". The prompt-size conclusion
survives only because both arms were equally underpowered and neither failed.
Second, at 0.4% a 100-sample gate catches the fault **33%** of the time while a
300-request campaign dies **70%** of the time — the gate is weaker than the thing it
is gating.

Still untested: server uptime or accumulated state, concurrency, and specific
generated token sequences.

Do not tune `--local-preflight-samples` in response to this. The gate is well built
and cheap (101 requests in 37 s); it simply cannot gate a fault with this shape.
Identifying the trigger is prerequisite to making the gate meaningful, and that work
belongs with the vLLM deployment (item 1b, C7), not with more preflight sampling.

**C7. The vLLM Harmony 500 is still unfixed and still ends sessions.**

**Added:** 2026-09-17 (first tracked; original date unknown).

Tracked as item
1b. Intermittent and bursty, deployment-side, not a CReM-agent defect; the earlier
"4-5% per request" figure is withdrawn. One exact `200012` failure is now identified
as an invalid `<|end|><|call|>` generated/constrained sequence, not parser-state
corruption. The `200002` form and the structured-decoding root cause remain unresolved.
The best historical single-server estimate is **~1 failure in 242 requests (0.4%)**;
at that rate a 300-request campaign dies about 70%, so campaign reliability remains
blocked regardless of policy quality.

## P0 — fix before a production docking campaign

### 1b. Identify the vLLM Harmony 500 trigger; sampling alone cannot gate it

**Added:** 2026-09-17 (first tracked; original date unknown).

**Status:** the sampling gate this item originally asked for was implemented in
`a68693e` and works — `--local-preflight-samples` (default 100), measures a rate,
never retries, fails closed, records the result in run provenance. It cost 101
requests in 37 s at effort=low. What it cannot do is detect this particular fault.
The remaining work is diagnosis, not more sampling.

**Problem:** `gpt-oss-120b` on vLLM 0.29.0 intermittently returns HTTP 500 from
`/v1/chat/completions`:

```
openai_harmony.HarmonyError: Unexpected token 200002 while expecting start token 200006
  vllm/entrypoints/openai/chat_completion/serving.py:970  parser.parse(...)
  vllm/parser/harmony.py:338  self._harmony_parser.process(token_id)
```

The exact captured `200012` occurrence was an invalid generated/constrained Harmony
stream: `<|end|><|call|>` while the parser correctly expected `<|start|>`. Exact-token
offline replay failed at the same index, excluding parser-state corruption for that
occurrence. The `200002` form is not yet captured exactly. `local_provider.py` raises
`LocalProviderError` and does not retry, which is correct per `docs/local-vllm.md` and
should stay, so any single occurrence ends the invocation.

**What has been ruled out.** Reasoning effort: it occurs at both `low` and `high`.
Conversation depth: 36 synthetic requests across depths 0–3 produced none. **Prompt
size: refuted by controlled test on 16 September 2026** — 100 requests with a
145-character system prompt and 100 with the real archived 20,244-character
`AGENT_CONTRACT.md` prompt, at effort=low, gave **0/100 and 0/100**. An earlier
1/10 observation on the contract prompt was noise.

**What the rate actually looks like.** Earlier wording in this item claimed roughly
"6 failures in ~130 requests, about 4–5% per request". **That is withdrawn.** It
pooled different conditions and implied a stationary rate the data does not support.
In a single session on 16 September the preflight ran **101 clean requests**, run
`lta4h-gptoss-70-low-r3` then died on a Harmony 500 within a few real requests, and
**200 further probe requests were clean** — 301 clean requests bracketing a genuine
failure. The fault is bursty or conditional, not a fixed per-request probability.

**Why this matters:** any occurrence ends a session, and sessions are long. The
defect ended `lta4h-gptoss-70-high` (4 launches, 4 failures), `lta4h-gptoss-70-low`
(at request 17), and a session of `lta4h-gptoss-70-low-r3`. A preflight declared the
server healthy immediately beforehand every time, including the 101-sample one.

**Remaining work:** repeat the structured-output A/B with adequate power and capture
the `200002` form exactly. Then change the vLLM/gpt-oss structured-generation
configuration or version upstream; CReM-agent must not repair the malformed stream.

**Do not** raise `--local-preflight-samples` in response to this, and do not add a
retry. 101 clean samples preceded a failing run; more samples of the same shape buy
nothing, and retrying would paper over a fault that must block the campaign.

**Validation:** for the gate itself, a stub OpenAI-compatible server with an
injectable failure rate at 0%, 1%, 5%, and 100%; assert it passes only at 0%, that
the reported rate is accurate, that no retry occurs, and that provenance records the
sampled rate. For the real defect, a soak that reproduces it under a named condition
— reproducers:
`crem-agent_test/crem-agent-lta4h-gptoss_70/probe_harmony_500.py` and
`probe_prompt_size.py`, with the evidence in that package's `RUN_ANALYSIS.md`.

### 2. Respect `--ncpu` as a hard total CPU budget

**Added:** 2026-09-02.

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

## P1 — correctness and restart work

### 6. Restore archived docking inputs instead of requiring original paths

**Added:** 2026-09-02.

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

### 8. Validate ProLIF behavior, not only installation provenance

**Added:** 2026-09-02.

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

**Added:** 2026-09-02.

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

**Added:** 2026-09-02.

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

**Added:** 2026-09-02.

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

### 10h. Test migration compatibility with composite stereo IDs

**Added:** 2026-09-02.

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

**Added:** 2026-09-02.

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

**Added:** 2026-09-02.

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

**Added:** 2026-09-02.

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

**Added:** 2026-09-02.

**Problem:** `seed_fragments()` repeatedly scans from row zero and doubles the scan
window to satisfy larger offsets after cross-radius deduplication. Deep exploration can
be increasingly expensive.

**Minimal fix:** Provide a cursor containing per-radius row positions and the bounded
deduplication state, or a run-local bounded catalog built once for agent inspection.

**Risks/tradeoffs:** A cursor must remain tied to the immutable CReM DB filesystem
identity and selected fragment set.

**Validation:** Page concatenation must equal a shallow exhaustive fixture with no
duplicates; benchmark deep pages on the real DB.

### 13a. Add a lifecycle for unconsumed candidate tokens

**Added:** 2026-09-02.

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

**Added:** 2026-09-02.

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

**Added:** 2026-09-02.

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

**Added:** 2026-09-02.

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

### 16a. Hypothesis: add a bounded `describe-tools` convenience command

**Added:** 2026-09-17 (first tracked; original date unknown).

**Hypothesis:** Agents may repeatedly print the complete `tool-manifest.json` because
extracting individual definitions with shell/Python commands is inconvenient or
error-prone. A local `crem-agent describe-tools <name>...` command could reduce context
usage without changing the service or scientific API.

**Before implementing:** First update the autonomous contract to require extracting
only the needed entries from `tool-manifest.json`, with one reliable Python example.
Inspect subsequent provider histories to determine whether full-manifest reads or
failed extraction commands remain common.

**Minimal implementation if supported by evidence:** Read the already generated local
manifest, validate requested names, accept at most ten names, and return only their
exact schemas and notes. Do not contact the service or add an agent mutation.

**Risks/tradeoffs:** This adds a public CLI command for behavior already possible with
Python. It is unnecessary unless observed runs show a recurring usability/context
problem.

**Validation:** Unknown names fail clearly, output is deterministic and bounded, no
service call occurs, and provider histories demonstrate lower manifest-related context
usage.

## P3 — migration and drift hardening

### 17. Add ordered version-specific migration steps

**Added:** 2026-09-02.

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

**Added:** 2026-09-02.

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

### 18c. Add authoritative DB integrity checks at controlled boundaries

**Added:** 2026-09-02.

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

**Added:** 2026-09-02.

Run a small real workflow through initialization, seed selection, seed docking,
multiple agent-chosen CReM steps (including a filtered transient), explicit product and
stereo selection, interrupted docking, process restart, continued docking, analysis,
iteration completion, and stop. Verify provenance, counters, budget, diversity status,
token consumption, restored inputs, and final DB consistency.

This should be a marked integration test with a small docking budget, not part of the
fast unit suite.

### 20. Add invariant/property tests around state transitions

**Added:** 2026-09-02.

Generate valid and invalid sequences of iteration, token, submission, docking, restart,
completion, and stop operations. Assert that successful docking count never exceeds
budget, terminal molecules never return to `PENDING`, consumed tokens are never reused,
closed iterations do not accept search logs, and every generated `mols` row has exactly
one matching provenance action.

## Confirmed exclusions (already fixed or intentionally unchanged)

- `select_crem_seeds` now reads `fragment_id`, `membership_row_id`, and `rationale`
  inside one guard with type and non-empty checks and names all three in the
  `ConfigurationError`. Previously `rationale` was read outside the guard, so a
  missing value raised `KeyError` and surfaced as `InternalServiceError`, which
  terminated run `lta4h-gptoss-70-low` at 0/70 dockings. Confirmed clean in runs
  `lta4h-gptoss-70-low-r2` and `lta4h-gptoss-70-high`. The related unvalidated
  run-ID lookup remains open as item 1a.

- Candidate submission replays server-issued provenance and repository insertion
  cannot bypass the token or final filter.
- Intermediates may violate property limits; only chemically valid single-component
  structure is required until final submission.
- A newly encountered legacy DB gets scored rows backfilled to `SUCCESS` without
  overwriting existing `FAILED` rows; repair of already-affected agent DBs remains
  tracked in item 10a.
- Docking score presence defines success even when pose conversion is unavailable.
- Docking results are persisted as EasyDock yields them.
- Iteration docking success/failure counters are exact derived caches of authoritative
  `mols` states and remain idempotent across repeated interruption and resume.
- Initialization is fault-recoverable: local mode atomically publishes a sibling
  SQLite file, while production publishes a fully validated hidden sibling directory;
  run-owned references remain relative and contained after the rename.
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

#11 — Bound query_compatible_fragments — major scalability issue

**Added:** 2026-09-17 (first tracked; original date unknown). Supplemental notes
for item 11, originally tracked on 2026-09-02.

Currently a broad CReM query may materialize all compatible fragment IDs before applying limit. With your large DB, this could consume large memory/time or effectively hang an agent operation. Real bounded pagination/cursor is important.
Yes — I think not modifying CReM is the better choice for your project.

The proposed architecture is sound:

Pinned CReM
    = authoritative chemistry
    = unchanged

crem-agent bounded inspector
    = read-only discovery helper
    = never authoritative

The most important guarantee is that the inspector only tells the agent, “these fragment rows appear compatible.” When the agent actually chooses one, the molecule is still generated by the official pinned CReM API, and submission replays that official CReM transformation. Therefore a false positive cannot corrupt the chemistry.

The only real concern is the false-negative case:

CReM would allow fragment X
but our bounded inspector fails to show X

Then the agent's visible search space becomes artificially smaller. That is why I would require strong equivalence tests against exhaustive CReM on small cases.

I would slightly strengthen the proposal:

Keep the compatibility inspector in one very small module.
Never monkey-patch/import-modify CReM.
Pin the exact CReM commit whose internals the inspector understands.
At startup, verify expected private function signatures/structures; if they changed, fail rather than guess.

Test:

bounded inspector pages == official exhaustive CReM-compatible rows

for mutate, grow, link, make_cycle, radii 3–5, and important parameters.

Keep apply_crem_operation(fragment_row_id=...) independent of the inspector.
If equivalence is uncertain for some operation/parameter, fall back to existing official CReM exhaustive behavior for that case instead of returning potentially incomplete results.

And importantly: I would not necessarily implement #11 immediately. First benchmark the existing method on several realistic broad queries against chembl33_sa25_noalerts. If memory/time is acceptable, leaving CReM completely untouched and keeping the current implementation is scientifically safer.

So my preference order is:

1. Existing CReM API, if performance is acceptable
2. Read-only bounded inspector in crem-agent + official CReM validation


#12 — Avoid replaying all products for deep paging — major scalability issue

**Added:** 2026-09-17 (first tracked; original date unknown). Supplemental notes
for item 12, originally tracked on 2026-09-02.

If the agent explores multiple product pages, repeatedly regenerating everything from page zero creates roughly quadratic work. This can become very expensive during autonomous exploration.
