# Progress

## M1 architecture review

- Starting revision: `35f981f4694b16255f9c274bf1077dde80feb58e` (master).
- Experimental branch: `feature/chemical-space-exploration`.
- Completed five independent read-only reviews: architecture/state, CReM, scientific diagnostics, agent instructions/tools, and testing/security. The lead checked the iteration transaction, tool dispatcher and manifest, prompt templates, source pinning, and existing regression coverage. The CReM review checked the installed package source and commit provenance.
- Saved the full specification and consolidated plan alongside this record. Repository changes in M1 are limited to these three files. Existing untracked files were preserved.
- Validation performed: source and test inventory review. No runtime tests, benchmarks, model sessions, or HPC jobs ran in Phase 1.
- M1 approved. Clarifications recorded in the specification and plan. M2 component implementation authorized. M3 awaits separate approval.

After each approved milestone, record the relevant commits, completed work, exact test commands and outcomes, deviations, and open decisions here.

## M2 components ready for review

- `6fc4dbb` records the M1 clarifications, telemetry contract and component interfaces. `633ec34` implements the components.
- Foundation added normalized strategy configuration and a transactional optional iteration phase ledger. CLI and trusted service wiring expose authoritative phase, budget allocation and compact recovery references.
- The immutable CReM adapter counts unsampled grow/mutate occurrences in a bounded worker. The typed service journals started and finished observations separately from scientific state and returns the query ID.
- Diagnostics and transformation export report producing phase and bounded structural evidence. Claude and Codex use shared conditional strategy templates and manifest entries.
- Independent review checked central authorization, immutable access, phase attribution, defaults and error paths. Review follow-ups added compact checkpoint references, UTF-8 rejection, query IDs on typed worker failures, and an explicit operator procedure for detecting gaps.

Targeted validation with local Unix socket binding enabled:

```bash
PYTHONPATH=src /home/sany/Workspace/Projects/articles/crem-agent/.venv-umap/bin/python \
  -m pytest -o addopts= -q -rs tests/test_cli_config.py tests/test_rpc_boundary.py \
  tests/test_search_strategy.py tests/test_transformation_potential.py tests/test_crem_immutable.py \
  tests/test_search_diagnostics.py tests/test_transformation_export.py tests/test_autonomous.py \
  tests/test_session_rpc.py tests/test_session_rollover.py tests/test_mid_iteration_rollover.py \
  tests/test_seed_queries.py tests/test_sqlite_policy.py tests/test_isolated.py
```

Result: **518 passed, 3 skipped** in 17.20 s. Skips were two opt-in Bubblewrap tests and the real Claude subscription test. `git diff --check` passed. A first sandboxed attempt could not bind Unix sockets; the socket-enabled run resolved it.

Additional `pytest -o addopts= -q tests/test_crem_constraints.py --tb=short`: 57 passed, one failed because its fixture stores the repository symlink path and resume compares it with the canonical external CReM path. Reproduced the exact failing test on a clean archive of starting revision `35f981f` with the same fixture layout. The fixture issue remains for M3. For these runs an ignored local `v2.db` symlink pointed to the canonical external database.

Local real-data component benchmark: 16 radius-3 grow/mutate queries on canonical `../v2.db`, `chembl33_sa25_noalerts`, using four inputs of 6, 9, 20, and 29 heavy atoms and both unrestricted and specified sites. Each measured invocation included spawning the worker. All completed, with 0–30,394 occurrences, 0.276–0.825 s wall time and 98.92–360.92 MiB peak worker RSS. Four single-site grow cases selected for comparable semantics matched the existing distinct-row counts (15, 13, 12 and 12). Those grow cases took 0.280–0.438 s versus 0.256–0.358 s for the compatibility tool. Reproduce with a Python file guarded by `if __name__ == "__main__"`, constructing `CReMDatabase(Path("../v2.db"), "chembl33_sa25_noalerts", 3, 5)` and calling `transformation_potential` for both operations with `replace_ids=None` and each specified singleton. Exact SMILES/site pairs:

| SMILES | Site |
|---|---:|
| `c1ccncc1` | 0 |
| `CCOc1ccccc1` | 4 |
| `CC(=O)Nc1ccc(OCCN2CCOCC2)cc1Cl` | 6 |
| `CC(C)Oc1ccc(C(=O)Nc2ccc(OCCN3CCOCC3)cc2F)cc1` | 5 |

Initial bounds are 50,000 yields, 15 s and 4096 MiB worker address space, subject to stricter run limits. The benchmark excludes operator-journal I/O and is not a comparison of optimization strategies.

M2 stop point reached. M3 requires approval. Remaining work includes the full scripted local seed-to-docking and recovery workflow, full available regression suite, real-data end-to-end smoke if practical, final operator and experiment documentation, and independent integrated review. No HPC job or optimization campaign was submitted.

## M3 integrated validation

M2 approval authorized work through M3. Implementation commit `39290f2`
strengthens auto-only guidance on the opportunity cost of the remaining budget,
coverage, transformation availability, productivity, stagnation, and revisiting
neglected families. Scheduled phase and budget policies are the same as at M2.

Independent reviews covered configuration, phase persistence, recovery and
prompts, CReM counting and diagnostic interpretation, and telemetry, RPC and
filesystem controls. Two concrete issues were verified in the code and fixed.
A managed RPC potential call now requires the current session capability before
launching a worker or opening telemetry. A torn journal tail now blocks appends
before a query can run. Journal I/O error wrapping is confined to journal
operations so worker failures retain their own status. An older diagnostics
issue with malformed historical action JSON was noted separately and left out
of scope.

Five parameterized scripted workflows exercised actual CReM seed membership
selection and product generation, central typed dispatch and authorization, and
the existing fake docking backend. Each case docked one seed outside the budget
and four generated molecules inside it. They covered checkpointing and reopening
during exploration and exploitation, an independent CLI process inspecting
persisted open state, completed-iteration rollover, ready candidate recovery,
empty retries of completed docking, and export plus separate journal collection.
Auto exercised exploration → exploitation → exploration. Scheduled requested
a boundary at one success but the first two-molecule batch remained exploration.
Its realized allocation was two successes in each phase, with overshoot one.
The journal checks cover exact query/session/molecule/iteration/phase attribution,
pre-seed and between-iteration calls, interrupted starts, partial tails,
unavailable files, capacity and a worker I/O failure.

The pre-existing symlink fixture failure was resolved by recording the
canonical file path in `tests/conftest.py`. Production path checking was not
changed. An ignored `v2.db → ../v2.db` symlink was used during tests and removed
afterward. Commands from the repository root, with local Unix socket access
enabled for the full suite:

```bash
PYTHONPATH=src /home/sany/Workspace/Projects/articles/crem-agent/.venv-umap/bin/python \
  -m pytest -o addopts= -q tests/test_chemical_space_workflow.py \
  tests/test_rpc_boundary.py::test_potential_rpc_records_correlated_operator_events_without_state_changes \
  tests/test_crem_constraints.py --tb=short

PYTHONPATH=src /home/sany/Workspace/Projects/articles/crem-agent/.venv-umap/bin/python \
  -m pytest -o addopts= -q -rs tests
git diff --check
```

Targeted: **64 passed**, including all constraints tests. Full suite:
**1,069 passed, zero failed, 19 skipped**, with 11 existing dependency warnings.
The skips were 16 privileged OS integration cases, two opt-in Bubblewrap cases
and one opt-in real subscription test. Diff check passed.

### Real CReM worker validation

Canonical local `../v2.db`, set `chembl33_sa25_noalerts`, all modification
sites. The 9-heavy-atom and 29-heavy-atom inputs are the corresponding entries
in the M2 benchmark table above. For each input and radius 3, 4 and 5, independently
invoke `transformation_potential` with `replace_ids=None` and the following
parameters under the M2 worker limits:

- Grow: `{"min_atoms":1,"max_atoms":16,"min_freq":0}`.
- Mutate: `{"min_size":0,"max_size":16,"min_inc":-8,"max_inc":12,"min_freq":0,"replace_cycles":"partial_exo"}`.

| Heavy atoms | Operation | Radius | Status | Count | Wall seconds | Peak RSS MiB |
|---:|---|---:|---|---:|---:|---:|
| 9 | grow | 3 | complete | 32,668 | 2.197 | 412.5 |
| 9 | mutate | 3 | truncated | ≥50,000 | 1.936 | 483.3 |
| 9 | grow | 4 | complete | 16,843 | 0.525 | 312.0 |
| 9 | mutate | 4 | complete | 28,612 | 0.654 | 379.9 |
| 9 | grow | 5 | complete | 5,621 | 0.389 | 190.8 |
| 9 | mutate | 5 | complete | 25,997 | 0.619 | 366.7 |
| 29 | grow | 3 | complete | 3,966 | 0.442 | 148.8 |
| 29 | mutate | 3 | truncated | ≥50,000 | 1.060 | 490.2 |
| 29 | grow | 4 | complete | 158 | 0.414 | 110.7 |
| 29 | mutate | 4 | truncated | ≥50,000 | 1.547 | 496.5 |
| 29 | grow | 5 | complete | 71 | 0.382 | 108.1 |
| 29 | mutate | 5 | complete | 22,736 | 1.080 | 293.9 |

Run the benchmark loop from a Python file guarded by `if __name__ == "__main__"`
using the test interpreter above with `PYTHONPATH=src`. A tightened 0.01-second
deadline produced `timeout`, null count, and 0.063 s including cleanup. Running
broad 29-atom radius-3 mutation at a 1024 MiB address-space limit produced
`resource_limit`, null count and 0.634 s elapsed. An injected unexpected error
inside the spawned worker yielded `worker_error` and a null count in 0.279 s.
No workers remained after each call. Database identity stayed the same and no
SQLite sidecars appeared. Component tests verified fixed parameters, no product
assembly, and read-only operation. Integrated tests also verified no query
consumed a docking evaluation.

### Local real-provider attempt

A private disposable checkout/configuration was created at
`/tmp/crem-m3-real.TD8rkm` for one LTA4H seed and one generated docking
with Claude Sonnet low, QVina, auto strategy and potential enabled.
The standard local command was
`PYTHONPATH=./src python -m crem_agent.cli isolated-run --config ./config.yml`
with a 12-minute wall cap, repeated with the native Conda interpreter.
The first attempt reported filesystem isolation preflight failure. The native
Conda retry and diagnostic retry reported that Bubblewrap was denied while
setting up the user ID map. Each exited 2 before provider execution or run
initialization. No real LLM or real docking result was obtained. No isolation
restriction was relaxed.

M3 stopped for final review. No HPC job or full campaign ran. The local host's
isolation prerequisite remains for a live end-to-end validation. Scientific
efficacy remains unestablished.

## M3.1 final code hardening

Acceptance requires strict JSONL for both event types, rejection of invalid
starts before worker execution, and an explicit operational failure with
no scientific count when worker shutdown fails. Confirm existing authorization,
journal limits and immutable database protections through focused regressions,
the full local suite and independent review. Document process, host and storage
durability separately. This milestone is limited to local code and tests.

Implementation commit: `7c98707`.

- Confirmed that `recv_message` accepted `1e309` as infinity and the previous
  journal serializer emitted `Infinity`. The regression also failed against
  `a62d90b`. `potential_telemetry.py` now uses strict deterministic UTF-8 JSON
  locally. Invalid starts return `InvalidArguments` before an append or worker
  launch. Invalid finishes return `StateError` with the query ID and leave an
  unmatched start. The global codec, record and capacity limits, lock, mode and
  partial-tail handling are unchanged.
- Confirmed in code that `_run_potential_worker` discarded the result of
  `_stop_query_worker`. `crem_adapter.py` now reports
  `worker_cleanup_failed` with a null count if shutdown cannot be confirmed.
  Further potential workers in the same process are blocked until retained
  workers exit and can be reaped. Cleanup interrupts propagate and retain the
  handle. Normal success, zero counts, truncation, timeout, memory failure and
  unexpected worker failure keep their meanings.
- `test_rpc_boundary.py` exercises an overflowing wire exponent, nested
  nonfinite or unsupported data, invalid finishes, preserved bytes, strict
  parsing and subsequent valid queries. `test_transformation_potential.py`
  exercises bounded terminate/kill, stuck and interrupted cleanup, the
  cross-adapter guard and recovery, and the finished failure journal with
  unchanged authoritative DB bytes. The actual OS stuck-worker condition was
  not reproduced. Normal worker completion and timeout use real local processes.
- Independent review verified authorization and scientific-state invariance
  through the existing call path and identified a cleanup-stage interrupt gap.
  The final fix retains the handle in that path. The independent rerun passed
  10 selected tests with 13 deselected. No other concrete in-scope issue remained.
- The [experiment guide](../../chemical-space-exploration.md) records process
  interruption and rollover behavior, torn-line handling, and the lack of a
  persistence guarantee through host or storage loss. No per-query sync was added.

Exact local validation commands from the repository root, with Unix socket
binding enabled and an ignored `v2.db` symlink to the canonical fixture:

```bash
PYTHONPATH=src /home/sany/Workspace/Projects/articles/crem-agent/.venv-umap/bin/python \
  -m pytest -o addopts= -q -rs tests/test_rpc_boundary.py tests/test_transformation_potential.py \
  tests/test_chemical_space_workflow.py tests/test_session_rpc.py tests/test_search_strategy.py \
  tests/test_session_rollover.py tests/test_mid_iteration_rollover.py tests/test_crem_immutable.py

PYTHONPATH=src /home/sany/Workspace/Projects/articles/crem-agent/.venv-umap/bin/python \
  -m pytest -o addopts= -q -rs tests
git diff --check
```

Targeted: **197 passed** in 16.79 seconds. Full: **1,079 passed, 19 skipped,
0 failed** in 36.62 seconds. The same M3 skips remained: 16 privileged OS
integration cases, two opt-in Bubblewrap cases and one opt-in subscription case.
The fixture symlink was removed after testing. Diff check passed. Abrupt host
and storage failures were not exercised. No provider, deployment or HPC work
was performed. M3.1 stops here for review.

## Final worker lifecycle hardening

Implementation commit `279f019`. Both findings were confirmed on `1eed29f`.
An injected post-start `KeyboardInterrupt` was masked by `Process.close()`
raising `ValueError`. The real child was still alive and absent from the guard.
The test harness then killed and reaped it. In the event-controlled admission
test, a second request started a worker before the first request registered
its simulated failed cleanup.

In `src/crem_agent/crem_adapter.py`, startup cleanup checks public
`Process.pid` for an accessible launched handle. On an exception from
`start()`, cleanup runs under the admission lock and propagates the original
exception. Bounded cleanup and retained-handle publication share the admission
lock in normal and interrupted cleanup. Computation and result waiting run
outside the lock. This covers the startup case where a process handle is
available. It does not attempt recovery from interruption before multiprocessing
exposes a child handle.

`tests/test_transformation_potential.py` covers genuine pre-start failure,
injected interruption after a real spawn, simulated failed startup cleanup,
admission during successful, failed and interrupted cleanup, reaping and
resumed admission, and concurrent result waits. The real-child test checks
that the process was reaped and has a cleanup fallback if assertions fail.
The failed-kill and concurrent admission conditions use simulated processes
and synchronized threads. Test-created children were reaped and threads joined.
The independent reviewer reproduced both old failures and reviewed startup
ownership, exception preservation, lock scope and test synchronization.
The review's 13 selected tests passed and no remaining in-scope issue was found.

Exact local validation commands from the repository root, with Unix socket
binding enabled and the ignored `v2.db` symlink to the canonical fixture:

```bash
PYTHONPATH=src /home/sany/Workspace/Projects/articles/crem-agent/.venv-umap/bin/python \
  -m pytest -o addopts= -q -rs tests/test_transformation_potential.py tests/test_rpc_boundary.py \
  tests/test_session_rpc.py tests/test_chemical_space_workflow.py tests/test_crem_immutable.py

PYTHONPATH=src /home/sany/Workspace/Projects/articles/crem-agent/.venv-umap/bin/python \
  -m pytest -o addopts= -q -rs tests
git diff --check
```

To verify the regressions, the updated test file was copied to a temporary
archive of `1eed29f`, then this command ran from that archive:

```bash
PYTHONPATH=src /home/sany/Workspace/Projects/articles/crem-agent/.venv-umap/bin/python \
  -m pytest -o addopts= -q --tb=short \
  tests/test_transformation_potential.py::test_potential_interrupt_after_real_worker_start \
  'tests/test_transformation_potential.py::test_potential_admission_waits_for_cleanup_publication[failure]'
```

Both selected regressions failed on the baseline as expected and passed with
the fix. Targeted validation: **109 passed, 0 skipped, 0 failed** in 16.48 s.
Full suite: **1,086 passed, 19 skipped, 0 failed** in 38.30 s. The same 16
privileged OS, two opt-in Bubblewrap and one opt-in subscription tests were
skipped. Diff check passed and the temporary fixture symlink was removed.
The scoped lifecycle work stops here for review.

## Lifecycle audit follow-up

Three independent reviews found two remaining transformation-potential
lifecycle issues. An elapsed deadline did not prevent worker startup after
waiting for admission. Pipe-close errors and an interruption before acquiring
the cleanup lock could bypass cleanup. Admission now rechecks the deadline
under its lock. Pipe closure always reaches cleanup, and an interrupted first
lock acquisition is retried before propagating the interrupt. Cleanup
interrupts after lock acquisition still use the existing retained-worker guard.

All three simulated regressions failed against `f1fa4fa` before the fix.
The focused worker and immutable database suite passed 51 tests. The full
local invocation `PYTHONPATH=src python -m pytest -o addopts= -q -rs tests`
using the same test interpreter and canonical fixture as above passed
1,089 tests with 19 opt-in skips and zero failures. The three focused tests
also passed after strengthening the deadline regression to expire at lock
entry. `git diff --check` passed.
