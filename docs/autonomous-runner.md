# Autonomous Codex/Claude runner

## Automatic Bubblewrap mode

`crem-agent isolated-run` is the complete same-user lifecycle command. It accepts an
ordinary user-supplied `--workspace-root`; there is no PBS dependency or scheduler
detection. The tool creates `crem-agent-<run-id>/` below that directory and manages its
`work`, private home, temporary area, analysis environment, run snapshot, and socket.
Persistent authoritative state is kept separately under `--state-root/<run-id>/`.
The configured successful-docking count is the default completion target. The service
rejects an agent's early `AGENT_STOP` unless the run was initialized with the explicit
`--allow-agent-early-stop` policy; inability to generate any valid action and genuine
errors retain their separate terminal reasons.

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

For authentication, the launcher copies only the selected provider's required
subscription file(s) into the selected provider's private sandbox home. It never mounts
both provider directories or the full host home. Provider session/cache state persists
there so Codex or Claude can resume its local conversation. Credential replacement uses
verified directory descriptors and never follows agent-created destination symlinks.
The model process can necessarily read credentials required by its own client. No API
credential is persisted in authoritative metadata, generated contracts, or event logs.

Native provider executables are mounted as one read-only file. A recognized official
Node package wrapper is mounted at its package root, preserving its relative layout.
Unknown script/wrapper layouts are rejected rather than exposing a broad package,
environment, project, or home directory. The in-namespace runtime and authentication
checks are decisive and fail closed without a local-development fallback.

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
9. resumes the same thread neutrally if the run is still active;
10. returns the deterministic final summary only after `stop_run` is recorded.

The generated contract contains scientific responsibilities and invariants, not a
parent/fragment/site/ranking algorithm. The agent remains free to invent and revise its
strategy.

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
