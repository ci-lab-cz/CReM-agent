# Autonomous Codex/Claude runner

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
