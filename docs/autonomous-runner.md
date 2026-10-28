# Autonomous Claude, Codex, and local-LLM runner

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
discover the selected provider interface, and exercise its runtime/authentication or
local HTTP model endpoint inside the production mount policy first. Only then does the
tool initialize/resume authoritative state, create a SQLite backup, start a job-local
service outside Bubblewrap, and launch the provider. The provider preflight uses
disposable placeholder inputs, snapshot, and socket resources with the same mount
builder as the real launch. A failed preflight therefore cannot leave a new run behind.
Service and socket cleanup runs even after interruption or an abnormal agent exit.
If SQLite fails during `initialize-run` before a run directory is published, the
runner writes a redacted traceback, SQLite error code/name, and both database paths
to stderr; retain that job log for diagnosis.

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
General outbound domain allowlisting is not part of this boundary. The internal
molecular-design agent is untrusted and must remain inside the Bubblewrap/service
boundary; an independent malicious process already running outside it with the
same Unix-user privileges is outside this threat model.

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

Both subscription providers accept `--effort`, which is stored with the autonomous session and cannot
be changed when that session is resumed. Codex accepts `minimal|low|medium|high|xhigh`;
Claude accepts `low|medium|high|xhigh|max`.

For local providers, `rollover_context_tokens` is persisted in immutable run
configuration. Context projections combine provider-reported prompt tokens with a
conservative conversion of appended UTF-8 action/result bytes to tokens; byte counts are
never compared directly with token thresholds. A triggered context rollover logs the
observed context, projected context, threshold, and trigger reason.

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
On resume, authentication is tested using a disposable copy of the run-private credential.
For Claude this includes one minimal tool-free generation, because `auth status` alone
may not exercise an expired token's refresh path; this adds a small subscription request
at launch. Its disposable provider home is removed, so no probe session is retained.
Only if authentication fails does the launcher test a disposable copy of the current host credential;
it replaces the run-private credential only after that copy authenticates. A failed
fallback leaves the persistent run-private credential untouched.
The model process can necessarily read credentials required by its own client. No API
credential is persisted in authoritative metadata, generated contracts, or event logs.

Successful new-run preflight contributes only its validated credential file to the
persistent home. On resume, preflight first validates a disposable copy of the run's
credential. Only an authentication failure permits retry with the host credential;
runtime/isolation failures remain fatal. The validated credential is then atomically
copied back. Host history, settings, memory, and caches are never copied.

Native provider executables are mounted as one read-only file. A recognized official
Node package wrapper is mounted at its package root, preserving its relative layout.
Unknown script/wrapper layouts are rejected rather than exposing a broad package,
environment, project, or home directory. The in-namespace runtime and authentication
checks are decisive and fail closed without a local-development fallback.

The `local` provider mounts no provider executable and no Claude/Codex authentication
state. It connects to an independently managed OpenAI-compatible endpoint, such as
llama.cpp, vLLM, or SGLang, over the shared loopback network.
Remote OpenAI-compatible endpoints are an explicit option: supply
`--local-allow-remote --local-base-url https://HOST/v1`. HTTPS certificate and hostname
verification are mandatory, redirects are rejected, and the real endpoint and opt-in
are recorded in immutable provider provenance. Existing loopback configurations keep
their defaults and metadata format. The filesystem boundary remains enforced.

The preflight verifies
`/v1/models` and a schema-constrained chat response before run initialization. Local mode
is intentionally available only via `isolated-run` in this first implementation because
model-selected commands require the technical filesystem boundary. An optional API key is read from
`CREM_AGENT_LOCAL_API_KEY` or `--local-api-key-file`, passed through an anonymous
Bubblewrap argument file, removed from the runner environment, and never persisted.

Each local context receives a generated `local-<UUID>` provider-session ID. Provider-
visible prompts, structured actions, usage, and bounded command results are archived for
audit and recovery. A resumed active session reconstructs its context from that archive;
normal rollover starts a fresh context from the authoritative handoff and a bounded
operating summary containing the rendered typed-call prefix and manifest path. It does
not reload the full contract into every fresh context. The implementation does not
request, depend on, or archive private chain-of-thought. Native function calling is not
required in this first version: JSON-schema actions drive the existing typed CLI.

When `--local-backend vllm` is paired with `--effort low`, `medium`, or `high`, the
provider sends that effort through Chat Completions and requests that vLLM omit reasoning
text from the response. Preflight then checks both a single-turn action and a short
command-result-follow-up sequence. Other backends retain their existing payload and
128-token preflight; reasoning effort is rejected rather than silently ignored. See
[local vLLM reasoning models](local-vllm.md).

For remote providers, `--local-reasoning-api openai` enables standard reasoning
settings without declaring a vLLM backend. Preflight output allowance and an extra
command/result exchange are also explicit options; see [MetaCentrum models](metacentrum.md).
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

All providers default to no completed-iteration or mid-iteration rollover. Enable
completed-iteration rollover with `--session-rollover-every N`, and enable optional
context/request triggers separately. Existing runs retain their recorded policy;
when resuming with configuration validation, explicitly supply their original settings.
When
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
completed-iteration rollover. To disable the separate mid-iteration triggers too, set
`--rollover-context-size 0 --rollover-provider-requests 0`. No rollover is created once
the successful-docking budget is exhausted.

### Mid-iteration rollover

For the local OpenAI-compatible adapter, an explicitly classified
`OUTPUT_LENGTH_EXCEEDED` also triggers recovery, even with optional rollover disabled.
Safe failure telemetry is archived before propagation. The service atomically reuses a
valid current-session checkpoint or rebuilds an audited continuation from SQLite and
the latest valid strategy checkpoint, then retires the failed session. The successor
gets the normal bounded continuation, not the failed transcript or partial action.
Conversation-only state absent from persisted checkpoints is explicitly marked incomplete.

`--max-output-length-recoveries-per-iteration` defaults to `2`; `0` disables this recovery.
Retirement records enforce the cap across runner restarts and link the old session,
checkpoint, attempt, and successor. A third length failure, checkpoint failure, or
unrelated provider error still fails explicitly while preserving scientific state.
Missing failed-response token counters remain null; the existing aggregate usage
accounting is unchanged. No provider output or reasoning limits are adjusted.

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

Disabling these optional triggers does not disable the local provider's hard
context-capacity guard. An oversized projected request is still refused and may require
a recovery handoff before continuing; no-rollover is not an unlimited-context guarantee.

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

One fail-closed escape exists when the persisted transcript has already grown so large
that the bounded checkpoint request itself exceeds the hard provider input cap. On the
next invocation the runner retires with `HARD_CONTEXT_CAPACITY`; the service creates an
audited recovery checkpoint for that exact session, rebuilding authoritative state from
SQLite and carrying forward the newest previously checkpointed strategy when one
exists. The checkpoint marks `conversation_state_complete: false`, clears potentially
stale in-flight intent, records the capacity projection that justified emergency
retirement, and tells the successor to reconstruct current work from `inspect_run_state`.
Normal context- and turn-threshold retirement still requires a checkpoint written by
the retiring session.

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
