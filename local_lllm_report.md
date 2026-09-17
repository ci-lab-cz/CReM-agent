# Local LLM report — gpt-oss-120b as the CReM-agent policy model

Status as of 17 September 2026. Supersedes the Qwen3.8-27B assessment in
`CODEX_test_NOTE.md` for the local-provider question; the Qwen conclusions there
remain valid as the prior baseline.

Evidence for everything below: `crem-agent_test/crem-agent-lta4h-gptoss_70/`, in
particular `RUN_ANALYSIS.md` (per-run detail), `logs/`, `state/*/provider-history/`,
and the probes/verifiers listed at the end. Open work is tracked in `to_do.md` under
`### Claude to_do:`.

---

## 1. Executive summary

**gpt-oss-120b is a viable CReM-agent policy model.** It selects seeds, docks them,
opens iterations, enumerates CReM products, commits multi-step paths, submits
candidates and has them docked. The best run (`-394d12a-r2`, 17 September) reached
**three iterations and improved the docking score from -7.900 to -8.400** — the first
local-model run to beat its own seeds. Qwen3.8-27B never selected a single seed in 50
requests.

**It cannot yet be trusted to complete a 70-molecule campaign.** One external blocker
remains and one newly fixed internal blocker still needs real-run validation.

1. **Harmony 500 — diagnosed, upstream (C9/C7).** An exact-token capture during real
   agent traffic, plus an offline replay of those exact ids, shows the model emits an
   invalid Harmony boundary: `<|end|>` followed by the terminal `<|call|>` with no
   `<|start|>`. The manual parser fails at the same index, so **vLLM is rejecting
   correctly** and the parser-state hypothesis is excluded. The fix belongs upstream.
   `<|call|>` should not appear at all — CReM-agent uses no native function calling —
   so generation is escaping the structured-output channel (section 7).
2. **C13b — fixed in `7eb3aee`, validation pending (CReM-agent side).** The best run
   refused **24 consecutive shell invocations** at the hard input cap. The new audited
   recovery checkpoint removes that code-level deadlock without silently discarding the
   open-iteration continuation, but it has not yet run on the cluster (section 6).

**Most CReM-agent defects are fixed and validated**, including the rollover family: a
session retires with a null handoff, checkpoints and retires under an open iteration,
and hands its successor a bounded continuation an order of magnitude smaller
(section 5). **C15** is a testing gap rather than a defect — `394d12a`'s early return
has not yet been reached by any run.

**Read the validated results as "the agent can complete iterations", not "finish a
campaign".** Run `-394d12a-r2` completed iterations 1 and 2 and started iteration 3.
No docking batch larger than one molecule has run, and budget exhaustion has never
been approached (section 7a).

One methodological note for anyone continuing: several claims made during this work
were later withdrawn — a "~4-5% per request" failure rate, a prompt-size correlation,
a raw-token capture result, and a C14 diagnosis whose premise was wrong. Each is marked
where it appears. Treat single runs and sub-1,000-request probes as non-evidence for a
sub-1% fault; section 7 has the power table.

## 1a. Run index

Eighteen runs, all LTA4H, 70-molecule budget, `qgpu_exp`. "Bypass" means
`ROLLOVER_CONTEXT_SIZE=0`, used as a diagnostic to remove C0 from the path.

| run ID | date | contract | rollover | outcome |
| --- | --- | --- | --- | --- |
| `lta4h-gptoss-70-low` | 15 Sep | pre-fix | on | `rationale` KeyError -> `InternalServiceError` -> AGENT_STOP; 0/10 seeds |
| `-low-r2` | 16 Sep | `8158b4a` | on | manifest never found, 10 tool names invented; 0/10 seeds |
| `-high` | 16 Sep | `8158b4a` | on | 4 launches, 4 Harmony 500s; nothing reached |
| `-low-r3` | 16 Sep | `8158b4a` | on | **seeds 10/10, docked 10/10, best -7.900**; checkpoint dict-for-int ended it |
| `-low-r4` | 16 Sep | `0124d12` | on | **zero failed tool calls in 142 requests**; 66-prompt rollover loop |
| `-low-r5-norollover` | 16 Sep | `0124d12` | bypass | reached `apply_crem_operation` + `record_shortlist`; candidate-token flow undiscoverable |
| `-bc53b6e` | 16 Sep | `bc53b6e` | on | 68 rollover prompts; criteria 1/4/6 fail; context peaked 32,648 |
| `-bc53b6e-norollover` | 16 Sep | `bc53b6e` | bypass | model quit after 11 requests ("demo"); dud |
| `-bc53b6e-nr2` | 16 Sep | `bc53b6e` | bypass | **criteria 1-5 pass; 11 molecules, 11 docked, 1 generated** |
| `-88a7715` (a) | 17 Sep | `88a7715` | on | bounded prompt used twice; criteria 1/3/4 pass |
| `-88a7715-d` | 17 Sep | `88a7715` | on | **criterion 5 passes with rollover on**: submitted 1, docked 1; fallback to full contract 5x |
| `-48dabc4` | 17 Sep | `48dabc4` | on | contract once, provenance ok; **wedged on the hard-context guard**: 0 retirements, 0 submitted |
| `-942d6a0-c0` | 17 Sep | `942d6a0` | on, 12000 | **C0 passes**: retirement with null handoff, context 5,655 -> 633 |
| `-942d6a0` | 17 Sep | `942d6a0` | on, 20480 | **C13 sequence**: checkpoint -> retire -> continuation, 19,827 -> 631 |
| `-942d6a0-b` | 17 Sep | `942d6a0` | on, 20480 | **fullest run**: 4 retirements, 4 continuations, **submitted 2, docked 2** |
| `-942d6a0-c` | 17 Sep | `942d6a0` | on, 20480 | terminated early, 0 submitted |
| `-394d12a-r1` | 17 Sep | `394d12a` | on, 20480 | Phase 1/2: 3 retirements, 3 continuations, 2 checkpoints, **submitted 2, docked 2**; 12/13 checks pass |
| `-394d12a-r2` | 17 Sep | `394d12a` | on, 20480 | **best science yet**: completed iterations 1 and 2, started iteration 3, submitted 2, **best score -8.400**; then wedged at the hard cap for 24 shell invocations |

Milestones first reached: seeds and seed docking in `-low-r3`; CReM generation in
`-low-r5-norollover`; candidate submitted and docked in `-bc53b6e-nr2`; the same with
rollover enabled in `-88a7715-d`.

---

## 2. Model and deployment

| | |
| --- | --- |
| model | `openai/gpt-oss-120b`, native MXFP4 |
| location | `/mnt/proj3/open-37-62/anikonenko/models/gpt-oss-120b` |
| size installed | 65.25 GB, 15 safetensors shards |
| architecture | 36 layers, 128 experts, 4 active/token, GQA 64/8, head_dim 64, alternating 128-token sliding window |
| server | vLLM 0.29.0, `--reasoning-parser openai_gptoss` |
| stack | torch 2.13.0, triton 3.7.1, transformers 5.17.0, openai-harmony 0.0.8 |
| hardware | 8x A100-SXM4-40GB (sm80), Karolina, `qgpu_exp`, account `open-35-19` |

The upstream repository also ships `metal/` (65 GB) and `original/` (65 GB); neither
is read by vLLM and both are excluded, saving 130 GB:

```bash
hf download openai/gpt-oss-120b \
  --local-dir /mnt/proj3/open-37-62/anikonenko/models/gpt-oss-120b \
  --exclude "metal/*" --exclude "original/*"
```

### GPU requirements — 2 GPUs is not enough

A100 is sm80 and has no native MXFP4 tensor cores. vLLM declares MXFP4 min capability
80 and selects **Marlin**, which keeps weights 4-bit rather than expanding to bf16
(confirmed in every server log: `Using 'MARLIN' Mxfp4 MoE backend`).

Measured at TP=8: **9.04 GiB weights + non-torch per GPU = 72.3 GiB total**, 1.03 GiB
peak activation, leaving 25.49 GiB per GPU of KV cache = 5,258,647 tokens, 160x
concurrency at 32K context.

| GPUs | raw | at 0.90 util | verdict |
| --- | --- | --- | --- |
| 2 | 79.0 GiB | 71.1 GiB | **insufficient** — below the 72.3 GiB of weights alone |
| 4 | 158.1 GiB | 142.3 GiB | comfortable, ~70 GiB for KV |
| 8 | 316.2 GiB | 284.5 GiB | used for all runs here |

Even at 0.95 utilization two GPUs leave ~0.7 GiB for KV, far too little for a
32,768-token context. **Use TP=4 as the minimum**, including for any isolation
configuration.

Cold load to a serving `/v1/models`: **281 s** first time, ~180 s with a warm
torch-compile cache.

---

## 3. Performance

Benchmarked with `benchmark_speed.py`, which reuses the exact schema, system prompt
and request shape from `src/crem_agent/local_provider.py`, so the numbers describe
real agent turns rather than generic completions.

| prompt tokens | effort | seconds per action | generated tok/s |
| --- | --- | --- | --- |
| 2,274 | high | 1.80 and 23.50 | 236 / 224 |
| 8,417 | high | 2.49 and 2.75 | 182 / 207 |
| 20,705 | high | 2.18 and 28.22 | 168 / 161 |
| 2,274 | low | 0.42 | 168 |
| 20,705 | low | 1.32 | 63 |

Against the Qwen3.8-27B baseline of ~67.75 generated tok/s, gpt-oss-120b sustains
**160-236 tok/s at effort=high** while being roughly 4x the parameter count.

Three caveats that matter for planning:

- **Latency at effort=high is bimodal**, not well described by a median. Identical
  requests took 1.80 s and 23.50 s, because the model sometimes reasons for ~5,000
  tokens and sometimes ~400. Budget **25-30 s per agent action**, not 2 s.
- **`completion_tokens_details.reasoning_tokens` is 0 in every response.** Reasoning
  clearly happens (effort=high spends 5,261 tokens where effort=low spends 70), so it
  is counted inside `completion_tokens` but not broken out. `local_provider.py` reads
  that field and therefore archives 0 reasoning tokens. Provenance gap only — the
  rollover guard uses `prompt_tokens`, which is correct.
- **A streaming "decode rate" of ~1,839 tok/s is an artifact** of vLLM buffering
  structured output with `include_reasoning: false`. Use the non-streaming column.

The 100-sample structured-output preflight added in `a68693e` costs **101 requests in
37 s** at effort=low — cheap enough to keep enabled.

---

## 4. Model behaviour as a policy

### Compared with Qwen3.8-27B

| | Qwen3.8-27B | gpt-oss-120b (effort=low) |
| --- | --- | --- |
| prompt growth | 4.4K -> 119.6K | 4.3K -> ~20K, within rollover |
| command diversity | identical-command loop, 29 seed pages | 28-39 distinct of ~31-40, 0-3 repeats |
| seeds selected | 0/10 in 50 requests | 10/10, typically in 35 s from cold |
| mutating actions | none | seeds, docking, iteration, generation, submission |

gpt-oss is **decisive and terse**. Its failure mode is the opposite of Qwen's: rather
than over-reading and never committing, it commits quickly and occasionally commits to
something wrong, then recovers.

### Where it needs help

**It does not explore to find things.** Before the contract named the manifest's
absolute path, it invented ten tool names (`submit_seeds`, `select_seeds`,
`list_tools`, `get_available_tools`, `generate_seeds`, `generate_candidates`,
`submit_candidates`, `list_available_tools`, `seed_missing`, `list_tool_commands`)
rather than locating `/workspace/work/tool-manifest.json`. Adding the absolute path to
`AGENT_CONTRACT.md` fixed this outright: on the next run it read the manifest as its
**second action**.

**It discovers required fields by trial and error.** Even with the sequence documented,
each session rediscovers `event_key` (required in isolated production mode),
`replace_ids` for `grow`, `primary_parent_id`, `steps`, `radius in 3..5`, and the
`trigger` enum. All produce actionable typed `ConfigurationError`s, so this costs
turns rather than correctness — but naming the required fields in the bounded rollover
prompt would recover several turns per session.

**It occasionally quits for a bad reason.** One run stopped after seed docking with
`detail: "No further actions implemented in this demo."`, having decided the run was a
demo. It then correctly retried with `NO_VALID_ACTIONS` after `AGENT_STOP` was
refused. This is temperature-1.0 variance, not a defect, and it is why a single run is
never sufficient evidence.

**Effort=high reasons ~8x more and did not help.** 6,380 estimated hidden tokens over
18 requests versus 2,034 at effort=low, with max 1,037 in a single request. It still
failed to locate the manifest in the run where that was the blocker, even after
`ls -R /workspace` had printed `work` to it. **effort=low is the better operating
point** for this workload on current evidence.

### On observing "thinking"

CReM-agent sends `include_reasoning: false` and never archives chain-of-thought, so
raw reasoning is **not recoverable** from run artifacts and was not reconstructed. Two
proxies are used throughout: the model's own `message` field (stated intent, archived
per action) and hidden-token volume estimated as
`completion_tokens - tokens(final JSON action)`.

---

## 5. CReM-agent defects found, fixed and validated

All five were found by running the agent, not by code review. Each is validated
against a subsequent real run.

| commit | defect | validation |
| --- | --- | --- |
| `8158b4a` | `select_crem_seeds` read `rationale` outside its validation guard: `KeyError` -> generic `InternalServiceError` -> agent stopped a healthy run at 0/70 | no recurrence in runs 2-11 |
| `1bf1221` | unknown/mistyped run ID surfaced as `InternalServiceError` | typed error returned |
| `0124d12` | typed RPC boundary validated key *names* only, never types; a dict where an int was expected reached SQLite and raised `sqlite3.ProgrammingError`, again surfacing as `InternalServiceError`. Three observed instances. | **zero failed tool calls in 142 requests**, and the model recovered unaided from a typed `ConfigurationError` |
| `cdf2c3c` + `bc53b6e` | the candidate-token flow was undiscoverable: `apply_crem_operation` issues no token (`candidate_token=None`), so the agent invented `"candidate-1"` and gave up | **criteria 1-5 passed**: `apply_multistep_path` with `product_index`, submit ok, dock ok, 11 molecules, 11 docked, 1 generated |
| `a68693e` | one-shot preflight could not see an intermittent provider failure rate | gate runs 101 requests in 37 s, fails closed, records the rate in provenance |
| `88a7715` | rollover created a fresh context then immediately told it to reload the full contract | bounded prompt works where reached: 0 contract reloads, handoff verified, 0 idle sessions |
| `57f44b2` | `docs/local-vllm.md` prescribed `effort=high` against the evidence | now reads `effort: low` |
| `141f5ca` + `f8a991d` | reasoning provenance was archived as a bare 0 | `reasoning_output_tokens_source` archived as **`reported_zero` x19** in run 12 |
| `48dabc4` | no hard cap on projected prompt size | **guard works** — max prompt 18,877 against a 24,576 cap, no oversized request reached vLLM; but see C13 |
| `394d12a` | a session already owning a checkpoint could be asked for a second one, deadlocking at the hard cap | **UNEXERCISED** — Phase 1 never reached the path; every checkpoint was runner-prompted. No regression: 3 retirements, 3 continuations, context 16,420->1,670 / 19,521->632 / 19,276->632 |
| `8546ade` | the bounded continuation prompt omitted required tool fields | **validated** by Phase 2: each field rediscovered at most once (`replace_ids` 1, `event_key` 1, `steps` 1, `primary_parent_id` 1) |
| `942d6a0` | the hard cap had no escape path, wedging the run | **C0 and C13 both validated**: retirement with a null handoff (5,655 -> 633), checkpoint -> retire -> bounded continuation (19,827 -> 631), and `candidates_submitted=2 docked=2` with rollover enabled |
| `7eb3aee` | hard-cap recovery still wedged when the current session had no checkpoint | unit and full suites pass; **real-run validation pending** |

The recurring theme is worth stating plainly: **four of these were opaque errors that
caused a capable agent to abandon a healthy run.** The agent behaved correctly each
time — told the service was broken, it stopped. Actionable typed errors changed the
outcome immediately.

---

## 6. CReM-agent validation items (C13b, C15)

### C13b — fixed in `7eb3aee`, real-run validation pending

Run `-394d12a-r2` made the best scientific progress of any local run, then wedged from
shell invocation 03 onward: 24 consecutive refusals, `observed_context_tokens` constant
at 21,352, projection 24,810 against the 24,576 cap, counters frozen.

This is C13's failure mode from a different entry point. Run 12 wedged at 18,877 before
any science; this wedges at 21,352 after three iterations and two submissions. The
checkpoint-prompted path that `942d6a0` and `394d12a` fixed is not the one failing —
seven checkpoint/retire events succeeded earlier in the same run.

`394d12a`'s early return fires only when a checkpoint already exists for the current
session. Here the cap is reached without that precondition. A plain unconditional
retirement would violate the service invariant that protects an open iteration from
losing its continuation. The safe escape is explicit: when even the checkpoint request
cannot fit, synthesize an audited recovery checkpoint from authoritative SQLite state,
carry forward the newest previously persisted strategy if available, mark newer
conversation-only state incomplete, clear stale in-flight intent, and then retire.

Commit `7eb3aee` implements this path and its focused and full test suites pass. It
must still be validated by resuming an archived-equivalent hard-cap state or reaching
one in a fresh real run; do not call the campaign blocker closed from unit tests alone.

### C15 — `394d12a`'s early-return path is untested

The other open CReM-agent validation item, and a *testing* gap rather than a defect. The
commit adds:
when the current iteration's checkpoint is already owned by the current session, retire
immediately rather than requesting another. Its comment notes that asking twice "can
deadlock at the hard input cap" — the C13 failure generalised.

Phase 1 never reached it. Every checkpoint in that run was runner-prompted:

```text
16:39:46  PROMPT:CHECKPOINT
16:39:47  AGENT CALLS record_open_iteration_checkpoint
16:39:48  PROMPT:CONTINUATION
```

Two prompts, two checkpoints, two prompted retirements — no checkpoint pre-existed at a
boundary. Verdict **UNEXERCISED**, not FAIL. To reach it the agent must checkpoint
voluntarily mid-turn, before the runner's boundary. Do not record `394d12a` as
validated until that is observed.

**C14 is closed, and its premise was wrong.** An earlier version of this report said
the bounded prompt omitted the required field names. It did not — `8546ade` had already
added them, so the runs showing repeated rediscovery were made *with* that prompt in
place. Phase 2 then passed: each field rediscovered at most once. One run each side, so
provisional until Phase 11 variance data exists.

### One caveat carried forward from the validation

Run `-942d6a0-b` recorded **4 `hard-context-capacity` refusals**. Unlike run 12 these
did not wedge: each was followed by a retirement and a bounded continuation, and the
run went on to submit and dock candidates. The interpretation rule allows a single
refusal that does not repeat, does not accumulate prompts, and recovers; four
recovered refusals is more than ideal but not the old deadlock. Watch whether the rate
grows over a longer run.

---

## 7. The vLLM Harmony 500 — diagnosed, still blocking

```text
openai_harmony.HarmonyError: Unexpected token 200002 while expecting start token 200006
  vllm/entrypoints/openai/chat_completion/serving.py:970  parser.parse(...)
  vllm/parser/harmony.py:338  self._harmony_parser.process(token_id)
```

`200006` is `<|start|>`; `200002` is `<|return|>` and `200012` is `<|call|>`, both
valid Harmony terminals. In the exact captured `200012` occurrence, generation emitted
an invalid `<|end|><|call|>` transition while the parser correctly expected a new
message. The `200002` occurrences have not yet been captured exactly, so do not assume
that every failure has the same malformed sequence.

### Strongest signal: it tracks structured output

Controlled A/B, same server, same archived conversations, same sampling, arms
interleaved request by request:

| arm | requests | HTTP 500s |
| --- | --- | --- |
| `response_format=json_schema` | 40 | **4 (10%)** |
| no `response_format` | 40 | **0** |

Fisher exact two-tailed p ~ 0.12, so this needs the ~1,000-request repeat to be
conclusive. It matches upstream vLLM issue #32791 (multi-turn GPT-OSS + JSON mode
fails while raw `/v1/completions` works).

### Documented upstream triggers are excluded here

- **`ignore_eos`** — absent from CReM-agent entirely; the provider payload has exactly
  seven keys. Excludes vLLM #50690.
- **speculative decoding** — no `--speculative-config` in the server script. Excludes
  vLLM #37295.
- **Harmony packaging collision** — only `openai-harmony 0.0.8` installed,
  `oss-harmony` absent, single dist-info owning the module.

### Historical failed capture method

The decisive experiment was to feed the **raw generated token IDs** of a failing request
into `openai_harmony.StreamableParser` directly:

```text
manual parser ALSO fails  -> the model generated invalid Harmony
manual parser SUCCEEDS    -> vLLM parser/streaming state bug
```

The first attempt was methodologically flawed and its result must be
disregarded: `capture_harmony_tokens.py` re-generates through `/v1/completions` after a
chat 500 but passes no grammar, so it produced a *different* token stream (it ran to
`max_tokens` every time). vLLM raises before returning output tokens, so the true
failing stream was not captured by that method. It has now been superseded by the
pre-parser instrumentation described under “RESOLVED” below; do not use regenerated
`/v1/completions` output as evidence about a failed chat request.

### Rate

Withdrawn: an earlier estimate of "~4-5% per request". It pooled conditions and implied
a stationary rate the data does not support. Best single-server figure is **~1 failure
in 242 requests (0.4%)** overall, but the structured-output arm above ran at 10%, so
the fault concentrates rather than distributing uniformly.

At 0.4%, a 100-sample preflight catches it 33% of the time while a 300-request
campaign dies 70% of the time — **the gate is weaker than the thing it gates.** No
amount of preflight sampling fixes this; the trigger has to be identified.

### Statistical power — read earlier probe results with care

| assumed rate | n=100 | n=120 | n=1000 |
| --- | --- | --- | --- |
| 0.4% | 67% | 62% | 1.8% |
| 1% | 37% | 30% | ~0% |
| 5% | 0.6% | 0.2% | ~0% |

(probability of observing *zero* failures)

Consequently the earlier "0/36" and "0/100" results — including the prompt-size
comparison — are underpowered against a sub-1% rate and mean "did not reproduce", not
"ruled out". **The prompt-size hypothesis was explicitly refuted**: 0/100 with a
145-character system prompt versus 0/100 with the real 20,244-character contract. The
original 1/10 that motivated it was noise.

### RESOLVED: the generated Harmony sequence is invalid, not the parser

Captured 17 September on the instrumented server during **real agent traffic**, 378 s
after start. The exact failing boundary:

```text
[88]  92                content
[89]  200007  <|end|>
[90]  200012  <|call|>   <-- offending
```

Replaying those exact token ids — no regeneration — into a fresh `StreamableParser`
failed at **the same index, same token, same error**. Per the decisive fork, the
generated sequence is itself invalid for Harmony: after `<|end|>` the format requires
`<|start|>`, and the model emitted the terminal `<|call|>` instead. vLLM rejected it
correctly. **The parser-state hypothesis is excluded for this instance.**

`<|call|>` is the tool-call terminal, and CReM-agent does not use native function
calling — it requests a JSON final response under a strict schema. Its appearance means
generation escaped the expected structured-output channel. That is the specific lead
now: why constrained decoding permits a tool-call terminal at a message boundary.

**Method.** `harmony_capture_patch.py` wraps
`vllm.parser.harmony.HarmonyParser.process_chunk` and the inner `StreamableParser
.process`, so the offending token is identified by position rather than inferred. It
writes the exact token list, offending index, +-32 decoded context and parser state,
then re-raises unchanged so vLLM still 500s and CReM-agent still fails closed. Launch
with `start_vllm_capture.sh`. This replaces the discredited regenerate-through-
`/v1/completions` method.

**Sampling note.** The same instrumented server produced **0 failures in 1,200 replayed
requests**, then caught one within ~14 invocations of real agent traffic. Real traffic
exercises this differently from replay; run the instrumented server during ordinary
campaign work rather than dedicated soaks.

**Not settled:** whether every occurrence has this shape (one capture; the other
observed token was `200002`, a different terminal), why the model does it, and why
structured output appears to concentrate it.

**Consequence for the plan.** Phases 5-7 (conservative server baseline, server
lifetime, `oss-harmony` A/B) were designed to discriminate *deployment* causes and are
now lower value — the fault is generation-side. Phase 4's structured-output A/B rises
in value, because it measures whether the constrained-decoding path is what admits the
malformed boundary. The mitigation is upstream, not in CReM-agent.

### CReM-agent policy on this failure — do not change it

A Harmony 500 must remain a provider failure that terminates the session. No silent
retry, no token stripping, no Harmony repair, no free-text fallback, no re-issuing the
scientific decision. Any of those would mask the deployment instability. Deployment-side
diagnostic logging is a separate matter and is fine.

---

## 7a. What remains unexercised

The previous report mixed 18-, 19-, and 20-run denominators. Until the archive census
is regenerated, the defensible milestone statement is:

| milestone | runs reaching it |
| --- | --- |
| seed docking | observed in at least 16 runs |
| `start_iteration` | observed in at least 14 runs |
| any candidate submitted | observed in at least 4 runs |
| a run completing `finish_iteration` | **at least 1** (`-394d12a-r2`, twice) |

Best counters ever reached: **2 iterations completed, a third started,
`candidates_submitted=2`, best docking score -8.400** out of a 70-molecule budget, in
`lta4h-gptoss-70-394d12a-r2`.
That run is also the only one to improve on the seed score.

Two iterations completed in one run, but substantial campaign paths remain untested:

- **Batch docking is unexercised.** `--max-dock-batch 10` has never handled a batch
  larger than 1. EasyDock behaviour at batch scale, CPU allocation, and partial-failure
  handling are all unobserved. `to_do.md` P0 item 2 (`allocate_docking_cpus()` can
  oversubscribe `--ncpu`) lives exactly in this path and has never been reached by a
  real run.
- **Later-iteration behavior has only one-run evidence.** Iterations 1 and 2 completed
  and iteration 3 started in `-394d12a-r2`; replication and longer-run behavior remain
  untested.
- **Budget accounting near the target is untested.** The
  `TOP_N_EXCEEDS_DOCKING_BUDGET` warning fires at initialization in every run
  (`max_successful_dockings=70`, `top_n=100`) and its consequences have never been
  observed, because no run approached the budget.
- **Diversity and top-N selection have never engaged.**
- **Restart across allocations with docking in flight** is untested deliberately;
  `to_do.md` item 19 asks for exactly this end-to-end restart experiment.

### Run-to-run variance is high and unquantified

Historical submission fractions used inconsistent denominators and mixed runs containing
defects that were later fixed. `lta4h-gptoss-70-942d6a0-c` also terminated early on
then-current code, so variance persists independently of the known bugs. Regenerate the
census, then measure fresh fixed-code runs before planning a campaign.

### A cheaper way to reach the untested paths

A 70-molecule run completed two iterations but consumed only two candidate dockings.
A deliberately small budget — for example `--max-successful-dockings 10` — should
reach budget exhaustion, a real multi-molecule docking batch and termination semantics
within fewer GPU-hours.

### TP=4 would halve the GPU cost

Section 2 establishes that the model fits comfortably on four A100s (72.3 GiB of
weights against ~142 GiB usable at 0.90 utilization). Every run so far has used TP=8.
This has never been measured and is a straightforward saving if throughput holds.

---

## 8. Recommended next steps, in order

1. **Validate the audited hard-cap recovery (C13b)** — implemented locally after the
   run-18 diagnosis. The service synthesizes a marked recovery checkpoint before
   retirement rather than bypassing the open-iteration checkpoint invariant.
2. ~~Catch one failure on the instrumented server~~ — **done**; the capture fired and
   the replay resolved it to invalid model generation (section 7). Remaining Harmony
   work: confirm whether all occurrences share that shape, and pursue the fix upstream.
3. **Repeat the structured-output A/B at ~1,000 requests per arm** for a conclusive
   rate. Do not run further short prompt-size probes.
4. **Boring-baseline isolation:** `--max-num-seqs 1 --no-enable-prefix-caching
   --no-async-scheduling --no-enable-chunked-prefill --enforce-eager`, **TP=4 minimum**
   on this hardware, then re-enable one feature at a time.
5. **Server-state test:** 2,000 consecutive requests on one server versus 20 x 100 with
   a restart between, to test the burstiness hypothesis.
6. **`oss-harmony 0.0.11` A/B** in a separate environment with `openai-harmony` not
   installed alongside. Experimental, not a presumed fix.
7. **Exercise `394d12a`'s early return (C15)** — needs a deterministic test or a run where the agent
   checkpoints voluntarily mid-turn before the runner's rollover boundary.
8. **Run a small-budget campaign (`--max-successful-dockings 10`)** to reach a real
   multi-molecule docking batch and budget exhaustion. Iteration completion itself is
   now exercised, but only in one run (section 7a).
9. **Measure run-to-run variance on fixed code** — the historical runs mix defects
   and inconsistent census denominators, so regenerate the run-level milestone table
   before quoting a success fraction.
10. **Measure TP=4** — the model fits, every run so far used TP=8, and this halves the
   allocation if throughput holds.
11. **Consider skipping the 101-request preflight on a resume** that has already gated
    the same server — run 12 spent ~1,515 of ~1,535 chat POSTs on repeated preflights
    for 19 archived agent requests.

Do not raise the budget above **70 molecules**. Consider *lowering* it temporarily,
per item 8, to reach the untested batch-docking and budget-exhaustion paths within a
single allocation.

---

## 9. Reproducing this work

Package: `crem-agent_test/crem-agent-lta4h-gptoss_70/`

| file | purpose |
| --- | --- |
| `start_vllm_gptoss.sh` | vLLM launcher, TP configurable |
| `run_crem_agent_70.sh` | the 70-molecule LTA4H run; `EFFORT`, `RUN_ID`, `ROLLOVER_CONTEXT_SIZE` overridable |
| `run_speed_test.sbatch` | 8-GPU speed test and acceptance gate |
| `benchmark_speed.py` | per-action latency and throughput using the real request shape |
| `trace_run.py` | renders a run's archived history as a decision trace |
| `verify_run.py` | checks the six contract-version acceptance criteria |
| `verify_rollover.py` | checks the five rollover criteria (see caveat below) |
| `verify_checklist.py` | checks the ten-point acceptance checklist, segmenting by **real provider session id** from `progress.log` |
| `probe_harmony_500.py` | varies effort, structured output, conversation depth |
| `probe_prompt_size.py` | short versus real-contract prompt, controlled |
| `probe_harmony_multiturn.py` | replays real archived conversations turn by turn |
| `harmony_capture_patch.py` / `start_vllm_capture.sh` | capture exact generated token IDs before Harmony parsing; preserve the original 500 |
| `RUN_ANALYSIS.md` | per-run detail for all eleven runs |

**Caveat on `verify_rollover.py`:** it segments on every injected prompt, but the
checkpoint prompt is appended *within* a session rather than starting one, so its
criteria 2-4 figures mix intra-session growth with genuine retirements. Fix the
segmentation before relying on those numbers.

Cluster conventions: `qgpu_exp` only, account `open-35-19`, 1-hour cap, ~5 minutes of
which goes to the vLLM cold load. Plain `qgpu` has no association for these accounts
and fails with a misleading `AssocMaxSubmitJobLimit`.
