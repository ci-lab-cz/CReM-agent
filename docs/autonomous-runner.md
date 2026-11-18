# Autonomous Codex/Claude runner

## Automatic Bubblewrap mode

`crem-agent isolated-run` is the complete same-user lifecycle command. It accepts an
ordinary user-supplied `--workspace-root`; there is no PBS dependency or scheduler
detection. The tool creates `crem-agent-<run-id>/` below that directory and manages its
`work`, private home, temporary area, analysis environment, run snapshot, and socket.
Persistent authoritative state is kept separately under `--state-root/<run-id>/`.
The configured successful-docking count is the completion target. The only terminal
reasons are `BUDGET_EXHAUSTED`, `NO_VALID_ACTIONS` when no valid actions remain, and
`ERROR` for an unrecoverable failure. There is no discretionary early-stop policy.

The order is deliberate: validate arguments, run a Bubblewrap/user-namespace preflight,
discover a narrowly mountable provider runtime, and exercise that provider's version
and subscription status inside the production mount policy first. Only then does the
tool initialize/resume authoritative state, create a SQLite backup, start a job-local
service outside Bubblewrap, and launch Codex or Claude. The provider preflight uses
disposable placeholder inputs, snapshot, and socket resources with the same mount
builder as the real launch. A failed preflight therefore cannot leave a new run behind.
Service and socket cleanup runs even after interruption or an abnormal agent exit.

The namespace exposes these logical paths:

```text
/workspace/work                 writable analysis workspace and current directory
/workspace/analysis-env         writable private Python environment
/workspace/home                 writable selected-provider private home
/workspace/run.sqlite3          read-only, automatically refreshed SQLite snapshot
/workspace/crem-db/v2.db        exact selected CReM DB, read-only
/workspace/inputs               archived experiment inputs, read-only
/workspace/service/agent.sock   typed authoritative service
/workspace/tool                 read-only client/runtime material
/tmp                            private temporary filesystem
```

The snapshot is refreshed after typed calls that can mutate authoritative state. Pure
read calls such as `inspect_run_state` do not repeat a full SQLite backup. A refresh
failure is reported as `ANALYSIS_SNAPSHOT_STALE` without misreporting an already
committed authoritative mutation as failed. The snapshot is suitable for arbitrary SQL
analysis but is not authoritative. The live database is not mounted. Docking still uses
its frozen service-side protocol; files copied or modified under `work/` cannot replace
its inputs.

Only exact experiment resources are mounted. In particular, the launcher does not mount
the user's normal home, a project/target parent directory, neighboring runs, host
`/tmp`, broad `/run`, container/service-manager sockets, D-Bus, or SSH-agent sockets.
Network is not isolated, because subscription clients and optional analysis package
installation require it. This is a filesystem/provenance boundary, not network
containment or hostile multi-tenant isolation.

When supplied, `--protein-h PATH` archives the hydrogenated protein PDB at
`/workspace/inputs/analysis/protein_h.pdb`. In isolated mode the typed
`analyze_interactions` tool automatically resolves and hash-validates that archived
PDB; the agent does not pass a receptor path. The logical file remains available for
custom analysis. This input is analysis-only and cannot replace the immutable receptor
used by the docking service.

When the archived docking configuration contains a valid Vina-style box, the launcher
also derives `/workspace/inputs/analysis/active_site.pdb` from `protein_h.pdb`. It keeps
whole residues with any atom inside the box expanded by `--active-site-margin` (5 Å by
default; use `0` for a strict box), including matching waters, metals, and cofactors. The
derived PDB is read-only, is never used for docking, and is not placed in model context
unless the agent explicitly reads or analyzes it.

Add other intended target resources with the repeatable
`--input logical/name=/host/path`. `--workspace` is an alias of `--workspace-root`. If
`--state-root` is omitted while a docking config is supplied, it defaults to
`service-runs/` beside that config.

Both providers accept `--effort`, which is stored with the autonomous session and cannot
be changed when that session is resumed. Codex accepts `minimal|low|medium|high|xhigh`;
Claude accepts `low|medium|high|xhigh|max`.

## Progress reporting and logs

Docking CPU allocation is chosen per `isolated-run` launch, including resume, in this
order: explicit `--ncpu`, YAML `ncpu`, then the current available CPU count.
The job-local service uses this allocation rather than the original run's CPU setting.
Original initialization metadata remains unchanged; iteration docking statistics record
the actual `ncpu_total`, `ncpu_per_complex`, and `dock_in_parallel` used for that batch.

`isolated-run` prints concise `CREM-AGENT` progress lines alongside the complete provider
event stream. Lifecycle lines show preflight, initialization/resume, service startup,
agent launch, and cleanup. Authoritative task lines show the current task and iteration,
tracked candidates generated, molecules submitted, successful/failed/pending dockings,
best raw docking score, remaining docking budget, and seed-docking progress. "Generated"
means candidates actually materialized by recorded in-run generation events; it is not an
estimate of the full compatible CReM space.

The seed fields distinguish selection from docking: `seeds=selected/required` and
`docked_seeds=successful/selected`.

Supply `--seed-poses poses.sdf --input-seed-smiles seeds.smi`
to retain docked/X-ray seed coordinates.
The YAML keys are `seed_poses` and `input_seed_smiles`; providing poses implies reuse.
SDF/MOL records must contain valid 3D coordinates and resolved stereochemistry; they
are checked against the existing physicochemical limits. Every supplied record must
have a finite `docking_score` property and is marked successful immediately. Missing,
blank, invalid, or non-finite scores fail initialization before the run is published.
No rescoring, protonation, embedding, minimization, or docking search is performed on
these supplied seeds; their stored poses remain unchanged. Scores must already be comparable to the run's scoring
function and receptor coordinate frame; imported scores are not independently verified.
Duplicate canonical molecules retain the first record, matching normal seed deduplication.

SDF/MOL seed poses require `--input-seed-smiles seeds.smi` (YAML: `input_seed_smiles`).
The SMILES file defines the search form explicitly:

```text
CN amine
CC(=O)O acid
```

Each SDF record's title (`_Name`) must match exactly one ID in this file. File ordering
may differ; missing/extra IDs, duplicate IDs, different heavy-atom connectivity, isotope
changes, or incompatible stereochemistry reject initialization. The search form may be
neutral while the pose is protonated, but tautomer/bond-order changes are not accepted.
Charges are not automatically removed, so permanent charges can be supplied explicitly.
The existing physicochemical limits apply to the search form.

The run archives the SMILES file as `inputs/input-seed-smiles.smi`. Canonical search
SMILES are stored in `mols.smi`; the original SDF form is retained in `smi_input` and
`smi_protonated`, with the untouched pose and score. CReM uses the search form; ProLIF
uses the supplied pose form. Heavy-atom correspondence is validated between these two
forms; equivalent full mappings are labelled `symmetry_equivalent`. Isotope-labelled
hydrogens and atom correspondences exceeding the symmetry bound are rejected.
Resume uses the archived input if the original SMILES file is omitted; explicitly
supplying a different SMILES file on resume is rejected by content hash.

For ProLIF, missing ligand hydrogens are added with coordinates to an analysis copy
using RDKit. This preserves the supplied charge/protonation state, existing atom indices,
and every existing coordinate; it does not run MolGpKa or predict a different pH state.
The stored pose and docking score remain unchanged. ProLIF details use
`analysis_atom_id` for that copy and `pose_atom_id` for the original stored pose.
Added hydrogens have `pose_atom_id: null`, `crem_atom_id: null`, and
`derived_hydrogen: true`; coordinates of participating hydrogens are retained in the
analysis archive. Original heavy-atom mappings remain in the CReM SMILES index space.

Set `n_seeds` to the desired total (for example, 2 for an SDF containing two seeds).
If fewer are supplied, the agent may select the remaining seeds and those new seeds
are docked normally. Selection provenance stores the input hash and score source.
Seed results never consume the
generated-molecule budget. Frozen seed inputs and explicitly supplied replacements
are checked by hash on resume. Generated molecules are docked normally. SMILES-only
seed input (`--input-seed-smiles seeds.smi`) is also docked normally and needs no pose
file. The old `--input-seeds`, `--no-redock`, and `--no_redock` options are removed.

After initialization the same concise lines are appended and immediately flushed to
`<state-root>/<run-id>/logs/progress.log`. The persistent file survives batch-job and
agent-session restarts and includes the selected provider plus the current provider
session ID when available. It intentionally excludes prompts, credentials, molecule
payloads, and host environment details, so it can be followed with `tail -f` while the
complete provider event stream remains in the disposable agent workspace.

When a run reaches a terminal state the log also records a compact `stage=provider-usage`
line with run-total, deduplicated provider-reported input, cache, and output token counts.
The totals are reconstructed from the integrity-checked service-owned event archive, so
terminal reruns and loss of disposable scratch do not change them. These are usage
metrics, not an estimated billing cost.

Unexpected docking-backend incidents are recorded separately in
`<state-root>/<run-id>/logs/backend-errors.log`. That service-private log contains the
incident ID, stage, backend, exception, and traceback, with recognizable credentials
redacted; the agent-facing RPC response remains sanitized and non-retryable.

For authentication, the launcher copies only the selected provider's required
subscription file(s) into the selected provider's private sandbox home. It never mounts
both provider directories or the full host home. Provider session/cache state persists
in one persistent provider home owned by that run, including across scratch loss and
rollovers. Ownership metadata is checked before reuse; homes from another run are
rejected. New runs reject non-empty published scratch and use temporary initialization
scratch until successful publication. Failed preflight scratch does not block a retry.
Credential replacement uses
verified directory descriptors and never follows agent-created destination symlinks.
The model process can necessarily read credentials required by its own client. No API
credential is persisted in authoritative metadata, generated contracts, or event logs.

Successful new-run preflight contributes only its validated credential file to the
persistent home. On resume, preflight first validates a disposable copy of the run's
credential. Only an authentication failure permits retry with the host credential;
runtime/isolation failures remain fatal. The validated credential is then atomically
copied back. Host history, settings, memory, and caches are never copied.

To select another subscription profile, pass `--agent-credentials-file /path/to/credential.json`
or set `agent_credentials_file: /path/to/credential.json` in run YAML (relative YAML
paths resolve beside that YAML). For Claude supply its `.credentials.json`; for Codex
supply its `auth.json`, regardless of the source filename. Only this file is copied,
atomically with mode `0600`; neither the original file nor its parent is mounted.
The host-only `metadata/provider-home.json` records the source path, never its contents,
for future authentication recovery. Resume first validates the run-private credential;
on authentication failure or a missing credential file it retries the recorded source.
An explicitly changed source is authenticated first and replaces the private credential
and recorded source only after successful preflight. Unsafe or unreadable private paths
remain fatal. Without a configured
source, the normal selected provider's host credential remains the default.

Native provider executables are mounted as one read-only file. A recognized official
Node package wrapper is mounted at its package root, preserving its relative layout.
Unknown script/wrapper layouts are rejected rather than exposing a broad package,
environment, project, or home directory. The in-namespace runtime and authentication
checks are decisive and fail closed without a local-development fallback.

Initialization logs distinguish SQLite failures using the database paths, SQLite error
code/name, and a credential-redacted traceback. Service readiness failures report an
early child exit status or the last bounded, redacted RPC error instead of only a
generic startup timeout.

The authoritative boundary manifest distinguishes this mode as
`same-user-bubblewrap`; it records the resolved Bubblewrap executable, digest, reported
version, and mount-policy version. A resumed run refuses a different executable or
mount-policy identity. This is distinct from the stronger `unix-service` two-identity
deployment.

Bubblewrap must be installed as part of the deployed Linux/Conda environment. If the
binary is missing or unprivileged user namespaces are disabled, `isolated-run` returns a
structured error before initialization and does not fall back to direct database mode.

`crem-agent run` turns the deterministic tool repository into a one-command autonomous
search process after an administrator has atomically initialized the target-specific
run. The identity split is intentional:

```text
administrator / crem-agent-svc: initialize and own authoritative run
search-agent:                    launch Codex or Claude and perform free analysis
Codex/Claude:                    choose the molecular-search policy
crem-agent-server:               validate and persist authoritative mutations
```

## Preconditions

1. The isolated service is running and the run ID already exists.
2. Run metadata contains the exact `agent_provider` and `agent_model` selected for the experiment.
3. Codex reports ChatGPT login, or Claude reports `authMethod: claude.ai` and a subscription type.
4. The active Python environment is the writable analysis environment, not the pinned
   service environment.
5. `search-agent` can connect to the Unix socket and read the approved immutable CReM
   DB, but cannot write service code, inputs, run storage, or control the service.

No API credential option exists. The launcher invokes the selected installed CLI,
uses an allowlisted child environment, and does not import an LLM SDK.

## Lifecycle

On the first invocation the launcher:

1. validates subscription login and authoritative run state;
2. verifies `--model` against immutable run metadata;
3. exclusively locks the agent workspace;
4. writes `AGENT_CONTRACT.md` and `tool-manifest.json`;
5. starts the selected provider CLI noninteractively with its isolated configuration;
6. records JSON events and atomically persists the provider session ID immediately;
7. allows the agent to use only typed RPC calls for authoritative mutations;
8. checks authoritative state when the agent completes a turn;
9. atomically creates a bounded authoritative handoff and retires the provider session
   at configured completed-iteration boundaries, or checkpoints and retires it
   mid-iteration once a context/request threshold is reached;
10. starts a fresh session from that handoff, or resumes the same active thread when no
    rollover is due;
11. returns the deterministic final summary only after `stop_run` is recorded.

The generated contract contains scientific responsibilities and invariants, not a
parent/fragment/site/ranking algorithm. The agent remains free to invent and revise its
strategy.

## Bounded iteration handoff and session rollover

Provider transcripts grow with every tool result. Resuming one session for a whole run
therefore makes later turns repeatedly reread an increasingly large context. A compact
file alone cannot prevent that growth while the same provider session remains active.

Automatic rollover is disabled by default for both providers: completed-iteration,
context-size, and provider-request thresholds are all `0`. To enable completed-iteration
rollover, supply `--session-rollover-every N`. The policy is immutable on resume. When
`finish_iteration` successfully completes an eligible iteration, one SQLite transaction
reconciles its counters, stores its state snapshot, builds a canonical handoff, records
the rollover, and marks the active provider session `RETIRED`. Eligibility requires no
pending docking, an authoritative state snapshot, a configured boundary, and remaining
docking budget. Retrying the identical completion is idempotent; changing the completed
iteration payload is rejected.

The handoff is generated deterministically from authoritative SQLite state rather than
by asking the model to summarize itself. It contains bounded structured strategy and
next-step priorities from `finish_iteration.state`, the top 20 generated molecules,
active/recent hypotheses, recent iteration conclusions and analysis references,
diversity status, and budget. Strings, nesting, lists, and each agent-provided state
section are bounded, and canonical JSON may not exceed 64 KiB. Poses, complete analysis
payloads, credentials, and host paths are excluded or redacted. Its SHA-256 is stored
and verified by `get_current_handoff`.

The isolated service authenticates runner-only session registration/event archival with
a private management capability that is not inherited by the provider process. Every
scientific mutation carries a separate capability for the active provider-session
generation; only its SHA-256 is stored. A fresh or resumed provider invocation rotates
that capability, so a detached old process cannot mutate state after its replacement is
registered. Neither capability is placed in prompts, command arguments, progress logs,
handoffs, or provider-event archives.

After retirement, all scientific mutations return `SessionRolloverRequired` until a
fresh provider session is registered. Read-only inspection remains available, and the
most recently retired session may still terminate the run before its replacement is
registered. The runner consults SQLite before every resume, so a crash after retirement
but before updating disposable `orchestrator.json` cannot accidentally resume the old
session. The new session receives a bounded continuation prompt with its typed command
prefix: inspect the run, retrieve the current handoff, and verify its hash. It reads
relevant contract sections only when a rule is missing or unclear, rather than routinely
loading the full contract. Both handoff retrieval and the compact state summary select
the same eligible continuation. Use
`--session-rollover-every N` for a wider boundary or `--no-session-rollover` to disable
rollover. No rollover is created once the successful-docking budget is exhausted.

### Mid-iteration rollover

Completed-iteration rollover only helps if iterations complete. The runner therefore
also checks context and request counts whenever a provider invocation returns while an
iteration remains open.

Two additional triggers therefore apply while an iteration is open:

```text
observed_context_tokens   >= --rollover-context-size        (default 0: disabled)
provider_requests         >= --rollover-provider-requests   (default 0: disabled)
```

The context trigger is primary because it measures the actual cost; it reads the
**current request's** effective size (`input` + cache read + cache creation), never a
cumulative total, so many small requests do not trip it. The request cap is the
deterministic fallback for a provider that stops reporting usable usage, so it is
counted from provider turns independently of usage reporting. Either may be disabled
with `0`. Both understand Claude's and Codex's differing usage field names. These are
post-invocation boundaries: one autonomous CLI invocation can overshoot either threshold
before it returns, because terminating it mid-turn would lose conversation-only state.

Retirement is never allowed to lose an open iteration:

```text
threshold reached
  -> runner asks the session for a checkpoint   (session A keeps its authority)
  -> record_open_iteration_checkpoint persists it
  -> runner verifies the row, then retires A
  -> fresh session B -> get_current_handoff -> continues the same open iteration
```

If the checkpoint turn fails or persists nothing, the runner logs and does not retire;
independently, `retire_provider_session` refuses to retire a session whose open
iteration has no checkpoint. The checkpoint rebuilds the open iteration's status,
hypotheses, candidate tokens, iteration molecules, shortlist, diversity and budget from
SQLite, and takes only `current_strategy`, `next_step_priorities`, `important_evidence`
and `in_flight` from the retiring session, under the same 64 KiB ceiling. Checkpoints
are append-only, so a retried attempt is distinguishable from a missing one.

`get_current_handoff` returns whichever continuation is newer and reports its `kind`,
so one prompt serves both rollover paths. A checkpoint is only offered while its
iteration is still open; a completed iteration always supersedes its own checkpoint.

### Trimmed built-in tool surface

Claude's harness ships ~27 built-in tools (`Task`, `Cron*`, `DesignSync`, `Workflow`,
`WebSearch`, …) whose definitions are a fixed per-request context cost whether or not
they are used. `--claude-tools` selects the built-in set actually loaded; measured cold,
the floor drops from ~27,200 to ~10,500 tokens per request.

```text
--claude-tools Bash,Read,Write   (default)
--claude-tools default            restore Claude's full built-in set
```

Only `Bash` reaches the typed CLI, so a list omitting it is rejected. `Read` and `Write`
back the contract's `--json-file` workspace convention. Note that `--allowed-tools` is
**not** an alternative: it gates permission while the harness still sends every
definition, so it saves nothing.

Because the polling tools (`Monitor`, `ScheduleWakeup`, `TaskOutput`) are not loaded, a
backgrounded command's output must be redirected to a workspace file; the harness
re-invokes the agent when the command exits, so no polling is required. The contract
states this. The value is pinned in `orchestrator.json` for the life of a session, like
the model. It has no effect on Codex, whose CLI has no comparable flag.

### On-demand full provider history

Compaction does not discard provider-emitted history. The runner sends each sanitized
event to the service as it arrives. The service re-sanitizes it, compresses it as an
independent gzip member, appends it to a session-specific service-owned archive, fsyncs
the archive, and records its sequence, byte offset, sizes, event type, iteration, and
SHA-256 in SQLite. Concatenated members keep the complete sanitized archive readable as
ordinary gzip JSONL while permitting integrity-checked random access to one event.

Archive paths and compressed files are never mounted into the sandbox or returned by an
RPC. At rollover, the retired session's disposable JSONL transcript is removed from the
writable workspace after all streamed events have been archived. This makes the typed
history interface the only path from a fresh session to retired provider transcripts.
Terminal provider token totals are reconstructed from every integrity-checked archived
event across retired and terminal sessions. The accounting therefore survives removal
of disposable transcripts and reports the same run total when a terminal command is
repeated. The usage query is runner-managed and is not exposed in the agent manifest.

The agent may use three read-only scientific-history operations:

```text
list_provider_sessions
search_session_history
get_session_history_page
```

Session listing uses a stable opaque cursor. Search accepts optional session, iteration,
tool, molecule, and hypothesis filters, scans at most 2,000 indexed events per call, and
at most 32 MiB of uncompressed event data per call, and returns short excerpts plus a
continuation cursor. Page retrieval can continue through an individual large event
using a sequence and UTF-8 byte offset encoded in its opaque cursor. Content and
event-count bounds keep the complete JSON response at or below 64 KiB, including JSON
escaping on the actual RPC wire.

Each listing, search, or page retrieval writes a small audit row containing the active
requesting session, requested session, sanitized request, result count, and returned
wire bytes. These audit writes do not alter molecular state and do not trigger an
analysis-snapshot backup. The archive includes only content actually emitted by the
provider—messages, tool calls/results, scientific explanations, and errors. It cannot
contain private model chain-of-thought that the provider never exposed.

## Restart and failure

`orchestrator.json` binds the workspace to one run, provider, model, and agent session. Running the
same command again resumes it. The authoritative DB remains the source of molecular and
strategy state; workspace state only reconnects the conversational thread and retains
non-authoritative JSONL events.

Ctrl-C terminates the current agent child and propagates. A nonzero agent exit leaves
the session resumable. A second launcher for the same workspace is rejected by an OS
file lock. If completed agent turns repeatedly make no authoritative state change, the
launcher exits with an error rather than looping forever; it does not stop or alter the
scientific run.

Useful safety caps:

```bash
crem-agent run --run abc123 --agent codex --model gpt-5.4-mini \
  --max-agent-turns 20 --max-stalled-turns 3
```

`--max-agent-turns 0` means no launcher-imposed turn cap. Neither cap chooses chemistry
or consumes docking budget.

## Same-user PBS/development mode

Where `sudo` and separate service identities are unavailable, initialize a local DB
and launch it directly:

```bash
crem-agent run --db /job/run.sqlite --local-dev \
  --agent codex --model gpt-5.4-mini \
  --analysis-prefix /path/to/crem-agent-analysis
```

No `crem-agent-server` is required. The launcher generates a typed direct-CLI prefix
and the autonomous agent performs the same workflow. `--local-dev` is mandatory so a
cluster job cannot silently claim the production trust guarantee. The DB directory is
writable to validated tool subprocesses and therefore also technically writable to
the same-user agent; the generated contract classifies the DB, deterministic code,
docking inputs/protocol, CReM DB, and protonation image as logically read-only and
forbids mutation outside typed tools. This is an advisory experimental boundary, not
OS enforcement.

## Optional Claude setup-token authentication

Claude also supports subscription OAuth tokens generated with `claude setup-token`.
See the [official authentication documentation](https://code.claude.com/docs/en/authentication#generate-a-long-lived-token).
Generate the token interactively outside CReM-agent and save only the token in a
user-owned file with mode 0600, outside the repository, run workspace, provider home,
and all other sandbox-mounted resources. Do not put the token value in YAML, shell
history, command arguments or committed files. Do not set `ANTHROPIC_API_KEY`.

Add to an existing isolated launch:

```bash
--agent claude --claude-oauth-token-file /private/accounts/claude1.token
```

Or use YAML:

```yaml
agent: claude
claude_oauth_token_file: /private/accounts/claude1.token
```

This option is mutually exclusive with `agent_credentials_file` and unavailable for
Codex. Existing credential-file authentication remains the default and is unchanged.
Token sources must be regular files, owned by the launcher user, inaccessible to other
users, bounded to 2 KiB, and neither symlinks nor multiply linked files. Source paths
inside any sandbox mount are rejected. Only the source path and authentication mode
are persisted in private runner metadata; the token is not copied into the mounted
provider home, scientific database, handoff or prompt. The source must remain available
on restart. Replacing its contents or explicitly selecting another source file is
validated on each launch; a change during preflight/launch is rejected. Existing runs
cannot switch between token and credential-file modes; use a fresh run ID.

The launcher passes the token through private Bubblewrap argument descriptors, never
process argv. The runner consumes it before spawning providers, protects its process
from sandbox inspection, and injects it only into Claude provider invocations. It sets
`CLAUDE_CODE_SUBPROCESS_ENV_SCRUB=1` to strip provider credentials from Bash/hook child
environments; CLI builds without this switch are rejected. The build-presence check
is not proof of every future CLI version's runtime behavior. Event output additionally
redacts the exact token. Provider histories, caches and workspace remain run-private;
sharing an account token does not share those files.

Token scrubbing forces Claude's default permission mode. Token-authenticated runs
therefore explicitly auto-approve exactly their `--claude-tools` list using
`--allowedTools`; the default list is `Bash,Read,Write`. An explicit list including
`Bash` is required (`--claude-tools default` is unsupported with setup-tokens).
Bubblewrap, scrubbing and typed service authorization remain enabled.

Claude also scrubs `CREM_AGENT_SESSION_TOKEN`. Token-authenticated runs therefore
keep that capability in runner memory, rather than passing it through the provider
environment or a credential file. The typed command prefix uses a run-local forwarding
socket. It accepts only kernel-verified descendants of the current provider process,
rejects management RPCs and other run IDs, and adds the capability when forwarding to
the authoritative service. The service still checks retirement and capability rotation.
The channel is closed after the provider invocation; the next invocation gets its own
process binding. Resume prompts supply the current command prefix.

On Linux, token scrubbing also requires Claude's inner Bash sandbox to work. Install
`bwrap` and `socat` in `/usr/bin` or the trusted Python/tool environment used to launch
CReM-agent (for example, add `socat` to that Conda environment). Its `bin` directory
is available read-only ahead of the writable analysis environment for token runs.
Preflight checks both executables inside the outer Bubblewrap sandbox before making
an authenticated model request. Installing a dependency elsewhere on the host does
not make it visible inside Bubblewrap. Do not disable scrubbing or either sandbox
to bypass a missing dependency.

Preflight requires `authMethod=oauth_token`, the first-party provider, and a successful
model request that executes Bash and an authenticated typed mutation against a
temporary probe service. The probe reuses the central session authorizer and writes
only a disposable SQLite marker, verified independently by the trusted launcher.
It checks that the Bash environment has neither the OAuth token nor the CReM capability.
A textual
“OK” without execution fails. This probe creates no scientific run and consumes no
docking budget. Status alone is insufficient: it can report logged-in even for a
dummy/expired token and may omit the subscription type.
Authentication failures do not fall back to another credential or
API billing. A long-lived token still has account usage limits and can be revoked;
renew it explicitly with the operator's setup-token flow. It does not grant Remote
Control or claude.ai connector access.

The repository has no account-quota endpoint checker. External campaign submitters
must separately verify whether their quota endpoint supports setup-tokens; an unavailable
quota result must not be interpreted as zero usage or a valid quota check.

Terminal Claude tool-permission denials produce `PROVIDER_PERMISSION_DENIED` with
`retryable=false` and `operator_review_required=true`, including when Claude exits
zero. The runner preserves its session for recovery and does not call `stop_run`.
External campaign schedulers must hold this error for operator review rather than
retrying it. No campaign scheduler is implemented in this repository.

Synthetic-token regressions cover command construction, real Unix RPC with mocked
Claude execution, and rejection of tool-free acknowledgements and permission denials.
Run the opt-in real subscription test **inside an allocated compute job**, using the
production Python environment and installed Claude/Bubblewrap:

```bash
CREM_AGENT_TEST_CLAUDE_TOKEN_FILE=/private/accounts/claude1.token \
CREM_AGENT_TEST_CLAUDE_MODEL=sonnet PYTHONPATH=src python -m pytest -o addopts= -q \
  tests/test_isolated.py::test_real_claude_setup_token_authenticated_mutation
```

Supply only the private token-file path, never its contents. This performs one model
generation and tests the production preflight without initializing a scientific run.
Restart, concurrent private homes and external quota-check compatibility still need
their separate real-provider validation. Never run cluster workloads on the login node.
