# Autonomous Codex runner

`crem-agent run` turns the deterministic tool repository into a one-command autonomous
search process after an administrator has atomically initialized the target-specific
run. The identity split is intentional:

```text
administrator / crem-agent-svc: initialize and own authoritative run
search-agent:                    launch Codex and perform free analysis
Codex:                           choose the molecular-search policy
crem-agent-server:               validate and persist authoritative mutations
```

## Preconditions

1. The isolated service is running and the run ID already exists.
2. Run metadata contains the exact `agent_model` selected for the experiment.
3. `codex login status` reports `Logged in using ChatGPT`.
4. The active Python environment is the writable analysis environment, not the pinned
   service environment.
5. `search-agent` can connect to the Unix socket and read the approved immutable CReM
   DB, but cannot write service code, inputs, run storage, or control the service.

No API credential option exists. The launcher invokes the installed `codex` executable,
uses an allowlisted child environment, and does not import an LLM SDK.

## Lifecycle

On the first invocation the launcher:

1. validates subscription login and authoritative run state;
2. verifies `--model` against immutable run metadata;
3. exclusively locks the agent workspace;
4. writes `AGENT_CONTRACT.md` and `tool-manifest.json`;
5. starts `codex exec` in workspace-write mode with automatic approval review;
6. records JSON events and atomically persists the Codex thread ID immediately;
7. allows Codex to use only typed RPC calls for authoritative mutations;
8. checks authoritative state when Codex completes a turn;
9. resumes the same thread neutrally if the run is still active;
10. returns the deterministic final summary only after `stop_run` is recorded.

The generated contract contains scientific responsibilities and invariants, not a
parent/fragment/site/ranking algorithm. Codex remains free to invent and revise its
strategy.

## Restart and failure

`orchestrator.json` binds the workspace to one run, model, and Codex thread. Running the
same command again resumes it. The authoritative DB remains the source of molecular and
strategy state; workspace state only reconnects the conversational thread and retains
non-authoritative JSONL events.

Ctrl-C terminates the current Codex child and propagates. A nonzero Codex exit leaves
the session resumable. A second launcher for the same workspace is rejected by an OS
file lock. If completed Codex turns repeatedly make no authoritative state change, the
launcher exits with an error rather than looping forever; it does not stop or alter the
scientific run.

Useful safety caps:

```bash
crem-agent run --run abc123 --model gpt-5.4-mini \
  --max-agent-turns 20 --max-stalled-turns 3
```

`--max-agent-turns 0` means no launcher-imposed turn cap. Neither cap chooses chemistry
or consumes docking budget.
