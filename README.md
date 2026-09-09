# CReM Agent Tools

This standalone repository combines a subscription-authenticated autonomous Codex/Claude launcher with an isolated deterministic scientific tool layer. The selected agent is the molecular-search policy. Deterministic code does not choose parents, sites, operations, fragments, ranking methods, or exploration/exploitation strategies.

The agent must be run through the user's interactive Codex/Claude subscription session. This repository does not call hosted LLM APIs, use OpenAI/Anthropic SDKs, accept API-key options, or require an API billing account. Subscription authentication is never stored in run databases; isolated execution copies only the selected client's required subscription state into its private sandbox home.

## Pinned scientific stack

- CReM `dev`: `0.3.2.dev20+gbd6d83a3b` (commit `bd6d83a3b`)
- CReM DB: schema v2, selected set fixed per run (default `chembl33_sa25_noalerts`)
- EasyDock: latest stable `1.3.1`
- ProLIF: installed from upstream `master` as explicitly required; every run records its resolved Git commit from PEP 610 metadata
- RDKit: `2026.03.5` in the supplied `crem-agent` environment

Run metadata records exact installed versions, VCS provenance when available, input hashes, score direction, CPU allocation, limits, and run configuration. The 44 GB `v2.db` is an immutable external input and is intentionally ignored by Git; its path, filesystem identity, schema, and fragment set are recorded instead of repeatedly hashing the entire file.

## Install

The supplied environment has already been populated during implementation. Create the
complete Conda environment from the repository root:

```bash
conda env create -f env.yml
conda activate crem-agent
```

Alternatively, use an editable installation in an existing development environment:

```bash
python -m pip install -e '.[test,docking,analysis]'
```

The Conda environment includes Bubblewrap. The Linux kernel must still permit
unprivileged user namespaces; `crem-agent isolated-run` checks this before creating
authoritative run state.

The analysis extra intentionally tracks ProLIF `master` per the experiment requirement. Inspect `run_metadata.dependency_versions_json` for its exact resolved commit. Docking executables and licensed/containerized protonation backends remain backend-specific external requirements.

When using the alternative pip installation, install Linux Bubblewrap separately in the
deployed OS/Conda environment. `isolated-run` locates it and never silently falls back
if Bubblewrap or kernel support is unavailable.

In isolated production, the autonomous agent installs additional scientific packages only in its writable analysis environment. The pinned service environment is administrator-owned and immutable. In non-isolated development it may install into `crem-agent` when needed, but must avoid changing the pinned stack during an active run and explicitly record whether a snapshot describes the service or analysis environment.

## Production isolated service

Production autonomous experiments use separate `search-agent` and
`crem-agent-svc` Unix identities. The service exclusively owns run databases,
archived inputs, installed deterministic code, and its pinned environment. The
search agent calls an explicit typed allowlist over a Unix-domain socket using a
logical run ID:

```bash
crem-agent call --run abc123 inspect_crem_db --json '{}'
crem-agent call --run abc123 query_seed_fragments --json '{"limit":20,"offset":0}'
```

See [production Unix-identity isolation](docs/production-isolation.md) for
provisioning, administrator-only run initialization, custom artifacts/analysis,
systemd hardening, and two-user validation.

## Autonomous run

For a local machine or batch node without `sudo`, the preferred one-command entry point
is `isolated-run`. `--workspace-root` is any user-provided directory; it is not tied to
PBS and may be local scratch, a cluster job filesystem, or another writable location:

```bash
crem-agent isolated-run \
  --run lta4h-r0 \
  --workspace-root /path/to/disposable-work \
  --state-root /path/to/LTA4H-P09960/service-runs \
  --crem-db /path/to/v2.db \
  --backend qvina \
  --docking-config /path/to/LTA4H-P09960/config_qvina.yml \
  --receptor /path/to/LTA4H-P09960/receptor.pdbqt \
  --protein-h /path/to/LTA4H-P09960/protein_h.pdb \
  --agent codex \
  --model gpt-5.4-mini \
  --effort low \
  --max-successful-dockings 50 \
  --max-dock-batch 10 \
  --session-rollover-every 1
```

`--max-successful-dockings` is a completion target as well as a hard upper bound.
By default the service rejects `AGENT_STOP` while successful dockings remain. Use
`--allow-agent-early-stop` at initialization only when early scientific stopping is
an intentional part of the experiment; `NO_VALID_ACTIONS` and `ERROR` remain available
for their respective terminal conditions.

`--workspace` is an alias of `--workspace-root`. If `--state-root` is omitted while a
docking config is supplied, it defaults to `service-runs/` beside that config. Add
other intended target resources with repeatable
`--input logical/name=/host/path`. The tool preflights isolation and the selected
provider runtime/authentication inside the real mount policy, then atomically initializes
or resumes the run, archives small inputs, creates a consistent read-only SQLite
snapshot, creates a private analysis environment, starts a job-local socket service,
launches the selected subscription client inside Bubblewrap, and cleans up the service.
Provider-local session state is retained for resume, while host credentials are copied
through symlink-safe directory descriptors. The analysis snapshot is refreshed only
after tools that can mutate authoritative state; a failed refresh produces an explicit
stale snapshot warning without changing the mutation's successful result.

The provider runtime is mounted read-only as either a native executable or a recognized
official package root with its layout preserved. Unknown wrappers fail before run
initialization; the launcher never compensates by mounting a whole home, Conda
environment, or project tree.

By default, each completed nonterminal iteration retires the current provider session
and the next iteration starts in a fresh Claude/Codex session. Before retirement, the
service atomically stores a deterministic handoff with the top 20 generated molecules,
bounded strategy/evidence, recent hypotheses and conclusions, diversity status, and
remaining budget. The canonical handoff is capped at 64 KiB and survives loss of the
disposable workspace. The fresh session retrieves it with `get_current_handoff`; it
does not reread the unbounded prior provider transcript. Use
`--session-rollover-every N` to retain one session for N completed iterations, or
`--no-session-rollover` to disable this behavior. The policy is immutable on resume,
and no rollover is created after the docking budget reaches zero.

The complete provider-emitted event stream is also retained after sanitization. Each
session is stored outside the sandbox as a service-owned concatenated gzip archive with
per-event SQLite offsets and SHA-256 integrity records. Retired transcripts are removed
from the writable agent workspace; they are not injected into a fresh session or placed
in its default context. When older detail is scientifically useful, the agent can call
`list_provider_sessions`, `search_session_history`, and
`get_session_history_page`. Searches return bounded excerpts and page reads return
bounded JSONL fragments with opaque cursors; no response may exceed 64 KiB on the wire.
Every retrieval is recorded with the requesting session and returned byte count. The
archive contains agent-visible provider messages and tool events, not private reasoning
that the provider did not emit.

In isolated mode, session registration and event archival are runner-authenticated and
cannot be invoked through an ordinary model tool call. Scientific mutations require a
rotating active-provider-session capability; retiring a session closes its mutation
authority, and registering the next session invalidates any detached predecessor. The
service stores only capability hashes, and capability values are excluded from prompts,
process arguments, progress logs, handoffs, and archived events.

`--protein-h` archives a hydrogenated protein PDB as the read-only logical input
`/workspace/inputs/analysis/protein_h.pdb`. In isolated mode `analyze_interactions`
automatically uses and hash-validates this archived PDB; the agent does not select a
receptor path. The file is also available for custom analysis. It is analysis-only and
never replaces the receptor or any other component of the frozen docking protocol.
When the archived docking configuration contains a valid Vina-style box, the launcher
also derives `/workspace/inputs/analysis/active_site.pdb` from `protein_h.pdb`. It keeps
whole residues with any atom inside the box expanded by `--active-site-margin` (5 Å by
default; use `0` for a strict box), including matching waters, metals, and cofactors.
The derived PDB is read-only, is never used for docking, and is not placed in model
context unless the agent explicitly reads or analyzes it.

Inside the namespace only `/workspace/work` and the private analysis/home/tmp areas are
writable. The run snapshot, exact CReM DB, and archived scientific inputs are mounted
read-only. The authoritative DB and deterministic docking process remain outside the
namespace; only typed socket calls can mutate them. The normal home, parent project
tree, neighboring targets/runs, broad `/run`, and host `/tmp` are not mounted. Network
access remains available. Only the selected provider's minimum subscription state is
copied into its private sandbox home; the model process can necessarily read the
credentials its own client needs, but the other provider and full home are not exposed.

`isolated-run` prints concise `CREM-AGENT` progress lines alongside the complete provider
event stream. Lifecycle lines show preflight, initialization/resume, service startup,
agent launch, and cleanup. Authoritative task lines show the current task and iteration,
tracked candidates generated, molecules submitted, successful/failed/pending dockings,
best raw docking score, remaining docking budget, and seed-docking progress. "Generated"
means candidates actually materialized by recorded in-run generation events; it is not
an estimate of the full compatible CReM space.

The seed fields distinguish selection from docking: `seeds=selected/required` and
`docked_seeds=successful/selected`. `inspect_run_state` likewise reports `seeds`,
`required_seeds`, and `missing_seeds`, so autonomous clients can select the required
batch without a probing mutation.

After initialization, the same concise lines are appended and immediately flushed to
`<state-root>/<run-id>/logs/progress.log`. The persistent file survives batch-job and
agent-session restarts and includes the selected provider plus the current provider
session ID when available. It intentionally excludes prompts, credentials, molecule
payloads, and host environment details, so it can be followed with `tail -f` while the
complete provider event stream remains in the disposable agent workspace.
When a run reaches a terminal state, the log also records a compact
`stage=provider-usage` line with run-total, deduplicated provider-reported input, cache,
and output token counts. The totals are reconstructed from the integrity-checked
service-owned event archive, so terminal reruns and loss of disposable scratch do not
change them. These are usage metrics, not an estimated billing cost.

Unexpected docking-backend incidents are recorded separately in
`<state-root>/<run-id>/logs/backend-errors.log`. That service-private log contains the
incident ID, stage, backend, exception, and traceback (with recognizable credentials
redacted); the agent-facing RPC response remains sanitized and non-retryable.

The older two-identity service deployment below remains the strongest administrative
boundary and is appropriate where those identities are available.

Run initialization remains an administrator operation because the search-agent Unix
identity must not choose or write authoritative paths/protocol files. Set `agent_model`
and `agent_provider` to the exact intended provider/model in the initialization
manifest. Then, from the
writable `crem-agent-analysis` environment under the `search-agent` identity:

```bash
codex login status   # must report: Logged in using ChatGPT

crem-agent run \
  --run abc123 \
  --socket /run/crem-agent/agent.sock \
  --agent codex \
  --model gpt-5.4-mini \
  --effort low
```

Or use a Claude.ai subscription (API/Bedrock/Vertex/Foundry authentication is rejected):

```bash
claude auth status --json   # authMethod must be claude.ai

crem-agent run \
  --run abc123 \
  --socket /run/crem-agent/agent.sock \
  --agent claude \
  --model sonnet \
  --effort low
```

This is the single command that starts the molecular-search agent after trusted run
creation. It creates a private analysis workspace under
`$XDG_STATE_HOME/crem-agent/runs/<run-id>` (or `~/.local/state/...`), writes the typed
tool manifest and scientific contract, launches the selected subscription CLI, and continues/resumes
the same provider session until `stop_run` makes the authoritative run terminal. Repeating
the exact command after interruption resumes the persisted thread and reconstructs
strategy from authoritative run state. `--workspace` can select another agent-writable
location. `--analysis-prefix` defaults to the active Python environment and must be
writable; the agent may install arbitrary scientific packages there.

Both providers accept `--effort`, which is stored with the autonomous session and cannot
be changed when that session is resumed. Codex accepts `minimal|low|medium|high|xhigh`;
Claude accepts `low|medium|high|xhigh|max`.

The launcher requires ChatGPT or Claude.ai subscription authentication, uses no hosted-LLM SDK,
does not accept API credentials, and gives the agent an allowlisted child environment.
Agent events and its session ID are stored only in the non-authoritative analysis
workspace. The deterministic run DB remains accessible only through typed RPC tools.
The launcher exits resumably on an agent-process error or after three completed turns with no
authoritative state progress; change this liveness guard with `--max-stalled-turns`.
`--max-agent-turns 0` (the default) means continue until terminal.

See [autonomous runner details](docs/autonomous-runner.md) for lifecycle and failure
semantics. The two-identity deployment and Bubblewrap same-user deployment are distinct
supported isolation modes; neither silently degrades to `--local-dev`.

## Non-isolated development mode

Direct database paths remain available for unit tests and debugging:

```bash
crem-agent initialize_run \
  --output experiment.agent.db \
  --crem-db ./v2.db \
  --crem-set chembl33_sa25_noalerts \
  --backend qvina \
  --docking-config config.yml \
  --receptor receptor.pdbqt \
  --protonation /home/nikonena/projects/gencrem/molgpka.sif \
  --compatible-query-timeout-seconds 360 \
  --compatible-query-memory-mb 8192 \
  --seed 42

crem-agent call --local-dev --db experiment.agent.db inspect_crem_db --json '{}'
crem-agent call --local-dev --db experiment.agent.db query_seed_fragments --json '{"limit":20,"offset":0}'
```

The same mode can launch the complete autonomous policy without `sudo` or a running
server, which is useful inside a single-user PBS allocation:

```bash
crem-agent run \
  --db experiment.agent.db \
  --local-dev \
  --agent codex \
  --model gpt-5.4-mini \
  --analysis-prefix /path/to/crem-agent-analysis
```

This supplies the agent with the same generated contract and typed tools, but the
database and scientific inputs are only *logically* read-only to the agent. Because
the agent and deterministic tool run as the same Unix identity, filesystem isolation
is not enforceable without permissions or a separate service identity. The contract
forbids direct SQL writes, file replacement, permission changes, protocol changes, and
deterministic-code modification; authoritative mutations must use the typed CLI.

> Same-user direct-library/`--local-dev` mode does not enforce the experimental
> trust boundary and must not be used for production autonomous-agent runs.

`call` accepts its JSON object through `--json`, from a regular UTF-8 file with
`--json-file PATH`, or from stdin when `--json` is omitted or `--json-file -` is used.
`--json` and `--json-file` are mutually exclusive, and payloads are limited to 1 MiB.
Prefer file or stdin input for multiline, long, or quote-sensitive payloads. Every
response is a compact JSON object with either `ok: true` or a structured error.
Expected argument/JSON validation, database, filesystem, and RPC transport failures use
`{"ok": false, "error": "<stable category>", "message": "<safe detail>"}`. Unexpected
programming defects are not converted by the CLI and remain visible during development.

The interface includes:

- run/state: `inspect_run_state`, `resume_run`, `start_iteration`, `finish_iteration`, `stop_run`, `summary`;
- seeds/CReM: `query_seed_fragments`, `select_crem_seeds`, `inspect_crem_db`, `inspect_atoms`, `query_compatible_fragments`, `inspect_fragment`, `apply_crem_operation`, `apply_multistep_path`;
- candidates: `get_candidate_properties`, `filter_candidates`, `deduplicate_candidates`, `record_hypothesis`, `record_rejection`, `reject_candidate_token`, `record_shortlist`, `submit_for_docking`;
- docking/results: `dock_seeds`, `dock_pending`, `get_docking_results`, `list_best_molecules`, `inspect_molecule`, `inspect_pose`, `get_pose_atoms`, `get_budget_status`, `get_top100_status`;
- optional analysis: `inspect_target`, `analyze_interactions`, `get_interaction_details`, `record_custom_analysis`, `import_artifact`, `export_readonly_snapshot`;
- environment audit: `record_service_environment_snapshot` records the pinned deterministic service;
  the compatibility alias `record_environment_snapshot` has the same service-only meaning.
  `record_analysis_environment` records agent-submitted package/provenance data for the writable
  analysis environment. Dependency provenance is sanitized before output or persistence: URL
  user information, queries/fragments, credential fields, and identifying local paths are removed
  while package versions, remote repository paths, requested revisions, and commit IDs are retained.

`analyze_interactions` calculates ProLIF once and returns a compact summary with exact
interaction-type counts and the number of distinct interacting residues. Complete mapped
interaction occurrences are retained in a compressed, integrity-checked run artifact rather
than returned in provider context. `get_interaction_details` reads that artifact without
recalculation and provides bounded pages either by residue (stable alphabetical grouping, not
a scientific ranking), as full occurrences, or as the relevant ligand/protein atom tables.
Residue and interaction filters apply to the interaction views.
An identical request reuses the existing analysis only when the stored pose, raw pose mapping
data, receptor contents, interaction selection, and ProLIF/RDKit runtime versions match.
The complete evidence is atomically published under service-owned run storage as
`artifacts/analyses/prolif/<analysis-id>.json.gz`. It includes the exact SMILES, pose and
mapping hashes, sanitized package provenance, complete pose-to-CReM correspondence, relevant
ligand/protein atom descriptors, and every occurrence with all native ProLIF metadata fields
converted to JSON-safe representations.
Tool responses expose only its opaque ID, hashes, sizes, and paginated contents—not its
service-side filesystem path.

`select_crem_seeds` inserts the complete requested seed batch atomically. A selection
must include the `fragment_id` and `membership_row_id` from a radius-3
`query_seed_fragments` result. The service assigns exactly one reproducible random
stereoisomer when a selected or user-supplied seed has unassigned stereochemistry.

Direct `AgentService`, `RunRepository`, and `CReMDatabase` imports are for same-user development/tests only. A production search agent receives neither repository access nor an authoritative DB path and must use the socket tools. Candidate insertion remains internal and goes through `AgentService.submit_for_docking`, which enforces server-token replay and provenance validation.

## Important semantics

- `apply_multistep_path` returns a persisted server token for one concrete `candidate_smiles`. Repeating the same path returns the same token and its `ready`, `submitted`, or `rejected` status. A ready token may be extended through an over-limit transient, submitted once, or atomically rejected without consuming docking budget. Submission replays the complete CReM path and every recorded stereo-assignment boundary from the persisted primary parent.
- The agent proposes explicit atom sites from `inspect_atoms` and chooses among multiple CReM products. At each candidate-token endpoint, the service assigns at most one stereoisomer without materializing the full stereo space; assigned stereochemistry is preserved and transient steps within a single path are not sampled.
- `query_compatible_fragments` runs in a disposable process under frozen run-level time and address-space limits. Completed calls report elapsed time, rows discovered/returned, truncation, and termination status. A limit breach returns `QUERY_TOO_BROAD` with actionable refinements instead of hanging the service. This guard does not choose fragments and does not make the exhaustive CReM lookup genuinely paginated.
- The agent may skip compatibility enumeration, inspect the administrator-approved read-only CReM DB from its analysis environment, and propose any `fragment_row_id` from the configured set. `apply_crem_operation` independently validates set membership and exact operation/site/environment compatibility through pinned CReM before generating chemistry.
- Only the final candidate of a CReM path enters `mols`; transient intermediates are retained in structured action JSON.
- Intermediates must sanitize as valid single-component molecules but may violate the hard property limits. The final docking candidate may not.
- Every selected molecule is inserted as `PENDING` before preparation/docking. Molecule-specific failures become permanent `FAILED` rows; confirmed infrastructure interruptions leave the same row `PENDING`.
- External `KeyboardInterrupt`/`SystemExit` during EasyDock propagates to the caller after temporary-config cleanup. Results yielded before interruption remain persisted; unreturned molecules remain `PENDING` for restart.
- Canonical isomeric SMILES is unique across seeds, successes, failures, and pending rows.
- The successful generated budget is reconstructed from `parent_id IS NOT NULL`, `docking_status='SUCCESS'`, and non-null raw docking score.
- Raw scores are never normalized in `mols`, `agent_iterations.best_score_before/after`,
  or `run_metadata.final_best_score`. Only explicitly named `optimization_score` values
  and `agent_actions.score_change` use the larger-is-better normalization. Score
  direction is fixed and persisted at initialization. GNINA direction is derived from
  EasyDock's configured scoring mode; generic/server adapters require it explicitly.
- `--protonation` accepts EasyDock built-ins or an Apptainer/Singularity `.sif` path. SIF images currently use the EasyDock 1.2 file protocol (`protonate -i INPUT -o OUTPUT`) for compatibility with the pinned MolGpKa image. This compatibility path should be retired after the image supports EasyDock 1.3 streaming and both modes have proven equivalent outputs. Container paths are resolved, validated, hashed, persisted, and verified on resume.
- The actual score-ranked top N is evaluated directly. It is never repaired by diversity substitution.
- `number_transformation_steps` counts chosen steps actually executed in tracked paths; `number_generated_candidates` counts products materialized/returned by tracked CReM calls, not the theoretical compatible space. These values and `number_chemically_valid` are derived from idempotent `agent_generation_events`, never manually incremented. Production RPC generation requires an `event_key`; an omitted iteration resolves to the single open iteration, while generation with no open iteration requires explicit `scope: "POSTHOC"`. Low-level `CReMDatabase` calls remain deliberately untracked development primitives. Duplicate and physicochemical counters are independently derived from idempotent events in `agent_rejections`.
- Initial seed docking is explicit through `dock_seeds`; iteration 1 cannot start until every seed is terminal and at least one seed succeeded.
- `stop_run` is terminal: every optimization/search/docking/environment mutation is rejected afterward. An open iteration becomes `ABORTED`, and an exact repeated stop is idempotent while a different reason/detail is rejected. Read-only inspection remains available; custom analysis is stored with `analysis_scope='POSTHOC'` and cannot change the final run record.
- The CReM source DB is opened read-only for direct queries. Exact fragment application uses CReM's supported row-ID filtering callback, so RDKit graph editing cannot bypass compatibility.

## Migrations and restart

`schema_migrations` records the schema created during initialization; ordinary resume requires the current schema and performs no migration or counter-reconciliation writes. The new run schema retains its intended EasyDock/CReM-opt-compatible `mols` layout without repurposing raw score or pose fields. On resume, archived and ordinary external inputs are checked by hash; the very large immutable CReM DB is checked by filesystem identity, schema, and selected set. Mutable docking YAML inputs/scripts are copied into service-owned storage. Run-owned files are stored as containment-checked paths relative to the movable run root; immutable external dependencies remain absolute, hashed, and explicitly registered. Bare executable names are resolved once with `shutil.which()` and their absolute path, hash, and reported version are recorded, and OCI images must be digest-pinned. Production initialization builds a hidden sibling run directory and publishes it with one atomic rename only after metadata, inputs, protocol, optional seeds, SQLite WAL, and provenance validate. Same-user initialization similarly publishes a completed sibling SQLite database with `os.replace()`. At initialization, each run receives its own frozen docking-protocol manifest covering the backend, score direction, CPU allocation, protonation, archived target/config files, executable/container dependencies, relevant package versions, and deterministic tool source. It is verified before every real docking call. Different runs may deliberately use different protocols for different targets; no global protocol allowlist or cross-run equality requirement is imposed. All known SMILES, pending states, successful budget, incomplete iteration, and latest immutable state snapshot are reconstructed from SQLite.

Older or unversioned run databases are not automatically upgraded or certified during resume. Initialize a new isolated run through the trusted administrator path.

## Reference discrepancies followed deliberately

- CReM-opt's GA, population/archive, selection, survival, convergence, and implicit search heuristics were not copied.
- The standalone `mols` schema remains the specified EasyDock-compatible schema; optional CReM-opt analysis/GA extension columns are deliberately not copied.
- CReM-opt's special ringless diversity key was not reused. Final diversity uses exact canonical Bemis–Murcko scaffolds, with an empty scaffold for ringless molecules.
- CReM-opt historically inferred score direction from the backend name. This tool persists the actual configured direction because GNINA can produce either affinity/minimizing or CNN/maximizing scores.
- The corrected specification allows over-limit transient intermediates; only their chemical validity and absence of path cycles are enforced before the final hard filter.
- EasyDock 1.3.1 has no declared package dependencies despite unconditional imports. The docking extra explicitly lists the minimal observed core dependencies.

## Validation

```bash
PYTHONPATH=src conda run -n crem-agent pytest
```

The suite uses fake docking for state/budget tests and the supplied schema-v2 DB for read-only CReM/set/capped-fragment integration checks.
