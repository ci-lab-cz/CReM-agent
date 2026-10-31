# Changelog

Important user-visible changes on `master`, reconstructed from Git history.
Historical sections describe development milestones, not published releases.
Changes present only on other branches are excluded.

## Unreleased — 2026-10-28

### Fixed-budget termination

- Removed `allow_agent_early_stop`, `--allow-agent-early-stop`, and the `AGENT_STOP`
  reason. Remove that setting from YAML/launch scripts; it is no longer accepted.
  Runs terminate only with `BUDGET_EXHAUSTED`, `NO_VALID_ACTIONS`, or `ERROR`.

### Run configuration

- Added `--input-seed-smiles` / YAML `input_seed_smiles` to pair explicit search
  SMILES with scored SDF poses by ID. Search and pose forms may differ in charge/H
  state while retaining compatible heavy-atom connectivity and stereochemistry.
  This file is required for all SDF/MOL seed poses. Used alone, it supplies seeds
  for normal docking.
- Added SDF/MOL seed-pose reuse with `--seed-poses` (YAML `seed_poses`). Providing
  poses automatically reuses them; `--input-seeds` and the `--no-redock`/`--no_redock`
  flags are removed. Supplied finite `docking_score` values are
  reused; missing, blank, invalid, or non-finite scores reject initialization.
  Input coordinates are retained and seeds remain outside the generated-molecule budget.
- Added `--config FILE.yml` to `isolated-run` and `initialize_run`.
  Explicit CLI arguments override YAML; relative YAML paths resolve from the
  configuration file's directory. Lists and parameter maps are replaced as a
  whole rather than merged.
- YAML loading rejects unknown or duplicate settings, invalid types, and
  non-regular files. Nonblocking reads prevent named pipes from hanging startup.
- Added `example/run_settings.yml` with a Claude Sonnet 70-molecule example,
  10 seeds, and settings for all four CReM operations. Adjust its input paths
  before use. YAML loading uses the existing PyYAML docking dependency.

### CReM constraints and agent freedom

- Added `--crem-radius` to fix a run's radius within 1–5. Without this option,
  the agent continues choosing within radii 3–5. Seed selection and exact
  membership validation use the lowest allowed radius.
- Added operation-specific `crem_parameters` constraints. Scalars and singleton
  lists fix a value; multi-value lists require the agent to choose one concrete
  allowed value explicitly. Unspecified scientific parameters remain selectable.
- Enforced constraints across compatibility-query workers, individual
  transformations, multistep paths, and resume. Effective transformation
  parameters are recorded in product/path provenance.
- Retained protections against overriding database/set selection, deterministic
  seeds, callbacks, and other reserved controls.
- Removed the signature-only scientific argument allowlist. CReM validates
  additional keywords, including database-defined fragment-property filters.
  Recognized upstream parameter errors now provide structured feedback;
  unexpected programming errors continue to propagate.
- Added explicit property intervals such as `mw: {range: [100, 200]}`.
  Scalar-property lists remain discrete choices. Native `dist` and `ring_size`
  arrays retain range semantics; use `{choices: [5, 6]}` for discrete ring sizes.
- Validate every `replace_cycles` option before initialization using the pinned
  CReM normalizer.

### Mutation default

- `mutate` now defaults to `replace_cycles: partial_exo`, enabling partial-ring
  mutation with adjacent exocyclic side cuts. Explicit requests or configured
  constraints take precedence. Multi-value constraints still require a choice.
- Other operations retain their defaults. In particular, this change does not
  fix `make_cycle` to a six-membered ring.
- Updated agent instructions, README, tool documentation, and example notes.

### Compatibility and validation

- Database/set, radius constraints, and parameter rules are immutable on resume;
  conflicting restart settings are rejected. Use a fresh run ID for a new
  experiment with changed constraints or scientific defaults. Existing source
  integrity checks still apply when resuming historical runs.
- Last full suite for these changes: **607 passed, 20 skipped**;
  `git diff --check` passed. This does not establish cluster end-to-end validation
  of the latest changes; a fresh cluster smoke run remains necessary.

### Commits

- `afed3d0`, `e57f733`: run-owned constraints and agent guidance.
- `bf5b478`, `c3fcd0e`: YAML configuration, example, and documentation.
- `6eca179`, `193c20a`: parameter choice lists and instructions.
- `311aedc`, `8652955`, `76eec31`: property-filter support, parameter feedback,
  YAML file validation, and documentation.
- `0ea4062`, `dcd41b6`: `partial_exo` mutation default and documentation.

## 2026-09-09–2026-09-10 — Autonomous continuation and compact inspection

- Added mid-iteration checkpoints and context controls for provider sessions,
  with drift diagnostics and continuation from authoritative state.
- Compacted routine molecule responses and bounded manifest/run-state context.
- Moved autonomous instructions into Markdown templates and clarified the
  service boundary, local-development restrictions, and hypothesis-driven use
  of link and cyclization.
- Hardened stopping and candidate validation, including terminal semantics;
  corrected handoff diversity tie-breaking and live docking-protocol verification.
- Required an explicit radius for detailed fragment inspection.
- Added and refined local Claude Sonnet/LTA4H launch examples, including notes
  about the observing agent's environment.

Representative commits: `85218b5`, `d22e0fe`, `99c2d17`, `983a685`, `9e344d9`,
`5655bec`, `76a5b70`, `d42f4ba`, `9fa6139`, `468491e`, `d7f616f`.

## 2026-09-08 — Pose mapping and persistent scientific evidence

- Added pose-to-CReM SMILES atom mapping, summary-first pose inspection, and
  compact authoritative run inspection.
- Added read-only active-site protein views for focused target analysis.
- Persisted complete ProLIF evidence and added bounded detail retrieval.
- Expired unused candidate tokens when an iteration completes.
- Made provider-history archival idempotent and corrected duplicate usage accounting.

Representative commits: `1099a4b`, `e6ab44d`, `1943b52`, `2d73928`, `16c2122`,
`1cf6d09`, `75d48a7`, `9d33f67`.

## 2026-09-04–2026-09-06 — Session integrity, stereochemistry, and reporting

- Added bounded provider-session rollover, authoritative handoffs, archived
  history, and provider usage reporting. Subsequent fixes corrected terminal
  usage accounting.
- Added isolated provider-session capabilities and protections around session
  management, preventing retired sessions from continuing authoritative mutations.
- Preserved raw docking-score direction in summaries.
- Added deterministic single-stereoisomer assignment and candidate-token
  rejection/lifecycle handling, with matching autonomous guidance.
- Split product-generation and candidate progress metrics; reported infeasible
  diversity objectives without blocking deliberately short runs.
- Added bounded JSON-file/stdin request submission and validated rejection
  reasons before persistence.
- Expanded optional, evidence-driven analysis/search guidance and fixed
  isolated ProLIF protein selection.

Representative commits: `676c02e`, `acfb0b7`, `d971ebe`, `2c6c5a5`, `411c048`,
`f04bf22`, `532c26d`, `2003fc2`, `ed53494`, `2b39865`, `c3e6f4d`, `a46d033`.

## 2026-09-03 — Automatic Bubblewrap runs and operational diagnostics

- Added automatic isolated autonomous runs with sandbox-visible input paths,
  RPC projections, mutation-aware SQLite analysis snapshots, runtime containment,
  and provider preflight inside the intended sandbox.
- Added a Conda environment including Bubblewrap and adjusted Python requirements
  for the pinned scientific dependencies.
- Exposed hydrogenated protein inputs for agent analysis and ProLIF.
- Added persistent, user-friendly progress logs, authoritative seed progress,
  backend error diagnostics, and non-retryable docking failure reporting.
- Restored the file-based SIF protonation adapter and added a reproducible
  MolGpKa environment.
- Fixed pending-docking SQL filtering, made empty docking calls phase-safe,
  and hardened stopping and seed selection.
- Restricted default autonomous seed membership to radius 3 and extended the
  compatible-fragment query timeout. Later configurable-radius support is
  described in the current section above.
- Bounded molecule-ranking pagination and repaired isolated runtime paths.

Representative commits: `84a0463`, `b52a00b`, `6c3df59`, `051ee48`, `21436c0`,
`31b8ae2`, `bae4293`, `18e7845`, `e5d696f`, `463f773`, `105c83a`, `584642f`,
`2cb86f3`, `808bdfb`, `1a0565f`, `39c7642`, `97a0f83`, `b810e3a`.

## 2026-09-02 — Service boundary and subscription autonomous runners

- Added the isolated Unix-socket service boundary and frozen docking protocols.
- Added autonomous Codex and Claude subscription CLI runners, same-user
  development mode, effort controls, and lifecycle documentation.
- Fixed Codex launch permissions and writable roots on resume.
- Added bounded compatible-fragment queries in disposable workers.
- Replaced repeated large-fragment-DB hashing with cheap filesystem identity
  checks and made ordinary resume schema checks read-only.
- Made initialization atomically recoverable and candidate-token regeneration
  idempotent. Derived generation/rejection statistics from authoritative events
  and reconciled shortlist and docking counters from persisted state.
- Propagated docking interruptions and structured expected CLI errors.
- Sanitized dependency provenance before persistence.

Representative commits: `9b25185`, `544bf1b`, `eb9c94f`, `3d7bad3`, `5c412a9`,
`cd365a1`, `ca4917d`, `2d4eef9`, `c8dec69`, `2bd2e5e`, `2dd083d`, `10d8cfb`,
`1f5e016`, `4bed10a`, `9d9d2ec`, `bbeb34c`, `942267e`, `7e9f5bb`.

## 2026-09-01 — Initial implementation

- Added the initial CReM-agent implementation and project instructions.

Commits: `92708b6`, `bd030b0`.
