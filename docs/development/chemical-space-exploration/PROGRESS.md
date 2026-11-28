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
