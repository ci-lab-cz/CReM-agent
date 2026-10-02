# CReM Agent Tools

An autonomous Claude, Codex, or local-LLM launcher around an isolated deterministic
scientific tool layer. **The agent is the molecular-search policy.**
Deterministic code never chooses parents, sites, operations, fragments, ranking methods,
or exploration/exploitation strategy; it owns validation, chemistry, docking, provenance,
and data integrity.

Claude and Codex run through the user's interactive subscription session; no hosted-API
credential or billing account is used. The optional local provider calls an operator-run
OpenAI-compatible loopback server and never downloads model weights or manages inference
resources. Provider credentials are never stored in run databases.

## Documentation

| Document | Contents |
| --- | --- |
| [Autonomous runner](docs/autonomous-runner.md) | Bubblewrap mode, mount policy, lifecycle, session rollover and handoff, provider history, progress logs, restart and failure |
| [Production isolation](docs/production-isolation.md) | Two-Unix-identity deployment, administrator run initialization, systemd hardening, two-user validation |
| [Tool interface](docs/tool-interface.md) | Calling convention, the typed allowlist, seed selection, interaction analysis |
| [Semantics](docs/semantics.md) | Candidate tokens, docking states, budget, scores, iteration statistics, termination, migrations and restart |
| [Reference audit](docs/reference_audit.md) | What was inspected in CReM-opt/EasyDock/CReM, and the discrepancies followed deliberately |

## Pinned scientific stack

- CReM `dev`: `0.3.2.dev20+gbd6d83a3b` (commit `bd6d83a3b`)
- CReM DB: schema v2, selected set fixed per run (default `chembl33_sa25_noalerts`)
- EasyDock: latest stable `1.3.1`
- ProLIF: installed from upstream `master` as explicitly required; every run records its
  resolved Git commit from PEP 610 metadata
- RDKit: `2026.03.5` in the supplied `crem-agent` environment

Run metadata records exact installed versions, VCS provenance when available, input
hashes, score direction, CPU allocation, limits, and run configuration. The 44 GB `v2.db`
is an immutable external input and is intentionally ignored by Git; its path, filesystem
identity, schema, and fragment set are recorded instead of repeatedly hashing it.

## Install

```bash
conda env create -f env.yml
conda activate crem-agent
```

Or, in an existing development environment:

```bash
python -m pip install -e '.[test,docking,analysis]'
```

The Conda environment includes Bubblewrap; with the pip route, install it separately. The
Linux kernel must still permit unprivileged user namespaces. `crem-agent isolated-run`
checks this before creating authoritative run state and never silently falls back.

Docking executables and licensed or containerized protonation backends remain
backend-specific external requirements.

## Running

Three supported modes. Neither isolated mode silently degrades to `--local-dev`.

### Bubblewrap same-user (preferred without `sudo`)

One command handles the whole lifecycle. `--workspace-root` is any writable directory —
local scratch, a cluster job filesystem, anywhere — with no PBS dependency.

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
  --agent codex --model gpt-5.4-mini --effort low \
  --max-successful-dockings 50 --max-dock-batch 10 \
  --session-rollover-every 1
```

It preflights isolation and provider authentication inside the real mount policy, then
initializes or resumes the run, archives inputs, creates a read-only SQLite snapshot and a
private analysis environment, starts a job-local socket service, launches the subscription
client inside Bubblewrap, and cleans up. Only `/workspace/work` and the private
analysis/home/tmp areas are writable; the authoritative DB and docking process stay
outside the namespace and are reachable only through typed socket calls.

See [autonomous runner](docs/autonomous-runner.md) for the mount policy, rollover, history
retrieval, and log locations.

To keep one provider session for a short run, choose this when creating the run instead
of setting an artificially large rollover interval:

```text
--no-session-rollover --rollover-context-size 0 --rollover-provider-requests 0
```

The first flag disables completed-iteration rollover; the other two disable the
mid-iteration context/request triggers. The completed-iteration policy is immutable on
resume. A provider's own context limit still applies, so a long run may not fit in one
session.

### Local LLM through an OpenAI-compatible endpoint

Start a compatible server separately. CPU threads, NUMA placement, GPU layers, model
download, and server lifetime remain operator-managed. `llama-server` is the lightweight
CPU/GGUF option:

```bash
llama-server \
  -m /models/qwen3-coder-30b-a3b-instruct.gguf \
  -c 32768 --jinja --host 127.0.0.1 --port 8080
```

Then select the local provider in the same isolated lifecycle command:

```bash
crem-agent isolated-run \
  --run lta4h-local-r0 \
  --workspace-root /path/to/disposable-work \
  --state-root /path/to/LTA4H-P09960/service-runs \
  --crem-db /path/to/v2.db \
  --backend qvina --docking-config /path/to/config_qvina.yml \
  --receptor /path/to/receptor.pdbqt --protein-h /path/to/protein_h.pdb \
  --agent local --model qwen3-coder-30b-a3b-instruct \
  --local-base-url http://127.0.0.1:8080/v1
```

The endpoint is loopback-only in this first implementation. If authentication is enabled,
set `CREM_AGENT_LOCAL_API_KEY` or pass `--local-api-key-file`; the value is privately
injected into Bubblewrap and is not persisted. Defaults are a 32K model context, 4096
output tokens, temperature 0.2, top-p 0.9, seed 0, and rollover at 24,576 prompt tokens.
GLM-4.7-Flash and Qwen3-Coder-30B-A3B-Instruct are benchmark targets, not hard-coded
requirements.

Local mode requires the OpenAI-compatible `/v1/models` and `/v1/chat/completions` APIs,
JSON-schema response formatting, and usage reporting. llama.cpp, vLLM, and SGLang are
usable only when the selected server version/configuration provides those capabilities;
the preflight is decisive. `--local-backend` is immutable run provenance only; it does
not start or select an inference implementation. For a reasoning model served by vLLM,
`--effort low|medium|high` is recorded immutably, sent as `reasoning_effort`, and enables
a multi-turn structured-output preflight. See
[local vLLM reasoning models](docs/local-vllm.md) for the GPT-OSS configuration and
acceptance procedure. JSON-schema actions
request bounded Bash commands inside the same filesystem sandbox, rather than model-native
function calls. The model has the same typed `crem-agent call` surface and writable
analysis workspace as Claude/Codex; authoritative validation remains service-side.
Private chain-of-thought is suppressed from responses and is never archived.

### Two-Unix-identity service (strongest boundary)

Separate `search-agent` and `crem-agent-svc` identities, where available. The service
exclusively owns run databases, archived inputs, deterministic code, and its pinned
environment; the agent reaches it only over a Unix socket with a logical run ID.

```bash
crem-agent call --run abc123 inspect_crem_db --json '{}'
```

Run initialization stays an administrator operation, because the search-agent identity
must not choose or write authoritative paths or protocol files. See
[production isolation](docs/production-isolation.md) for provisioning, initialization, and
the `crem-agent run` launch commands for both providers.

### Same-user development (`--local-dev`)

Direct database paths for unit tests, debugging, and single-user allocations:

```bash
crem-agent initialize_run \
  --output experiment.agent.db --crem-db ./v2.db \
  --crem-set chembl33_sa25_noalerts --backend qvina \
  --docking-config config.yml --receptor receptor.pdbqt \
  --protonation /path/to/molgpka.sif --seed 42

crem-agent call --local-dev --db experiment.agent.db inspect_crem_db --json '{}'

crem-agent run --db experiment.agent.db --local-dev \
  --agent codex --model gpt-5.4-mini \
  --analysis-prefix /path/to/crem-agent-analysis
```

This supplies the same generated contract and core typed scientific tools, but the database
and scientific inputs are only *logically* read-only: agent and tool share a Unix identity,
so filesystem isolation is not enforceable. The contract forbids direct SQL writes, file
replacement, permission changes, protocol changes, and deterministic-code modification.

> Same-user direct-library/`--local-dev` mode does not enforce the experimental trust
> boundary and must not be used for production autonomous-agent runs.

## Context cost

Provider cost is dominated by context re-read per turn, not by output. Two launcher
controls bound it, both measured against a real pilot run:

```text
--rollover-context-size 64000        checkpoint and roll the session over after an
--rollover-provider-requests 20      invocation reaches this size, or after this many
                                     provider requests (0 disables either trigger)
--claude-tools Bash,Read,Write       built-in Claude tools actually loaded
                                     ("default" restores Claude's full set)
```

Rollover applies mid-iteration as well as at completed-iteration boundaries: after a
provider invocation returns, an open iteration can be checkpointed and handed to a fresh
session. This bounds growth across invocations, but one autonomous provider invocation
may exceed the threshold before returning. In the measured pilot configuration, tool
trimming reduced the fixed per-request floor from ~27,200 to ~10,500 tokens. See
[autonomous runner](docs/autonomous-runner.md).

## Budget and stopping

`--max-successful-dockings` is a completion target as well as a hard upper bound. By
default the service rejects `AGENT_STOP` while successful dockings remain; pass
`--allow-agent-early-stop` at initialization only when early scientific stopping is an
intentional part of the experiment. `NO_VALID_ACTIONS` and `ERROR` remain available for
their respective terminal conditions. See [semantics](docs/semantics.md#termination).

## Analysis environments

In isolated production the agent installs additional scientific packages only in its
writable analysis environment; the pinned service environment is administrator-owned and
immutable. In non-isolated development it may install into `crem-agent`, but should avoid
changing the pinned stack during an active run and must record whether a snapshot
describes the service or the analysis environment.

## Validation

```bash
PYTHONPATH=src conda run -n crem-agent pytest
```

The suite uses fake docking for state and budget tests, and the supplied schema-v2 DB for
read-only CReM/set/capped-fragment integration checks.
