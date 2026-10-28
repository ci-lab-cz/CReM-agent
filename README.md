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

See [CHANGELOG.md](CHANGELOG.md) for important changes and compatibility notes.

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
  --max-successful-dockings 50 --max-dock-batch 10
```

It preflights isolation and provider authentication inside the real mount policy, then
initializes or resumes the run, archives inputs, creates a read-only SQLite snapshot and a
private analysis environment, starts a job-local socket service, launches the subscription
client inside Bubblewrap, and cleans up. Only `/workspace/work` and the private
analysis/home/tmp areas are writable; the authoritative DB and docking process stay
outside the namespace and are reachable only through typed socket calls.

See [autonomous runner](docs/autonomous-runner.md) for the mount policy, rollover, history
retrieval, and log locations.

New runs default to no rollover. These explicit flags express the same policy:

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

## YAML run settings

`isolated-run` and `initialize_run` accept `--config FILE.yml`. Start from
[example/run_settings.yml](example/run_settings.yml), adjust paths, and run:

```bash
crem-agent isolated-run --config /path/to/test/run_settings.yml
# Override one setting for this invocation:
crem-agent isolated-run --config /path/to/test/run_settings.yml --ncpu 20
```

The example includes commented CReM parameters for `grow`, `mutate`, `link`, and
`make_cycle`. Remove entries you want the agent to choose freely.

YAML keys follow CLI option names with underscores, such as `workspace_root`,
`crem_radius`, and `max_successful_dockings`. `crem_parameters` is a nested mapping;
repeatable `input` entries are a list of `LOGICAL_NAME=PATH` strings. Boolean flags
use `true` or `false` (`true` supplies the flag; `false` leaves the normal default).
Relative file/directory paths, including input and SIF paths, resolve against the
YAML file's directory; paths supplied explicitly on the CLI retain normal CLI
semantics. Environment-variable interpolation is not performed.

Explicit CLI options override YAML, which overrides normal defaults. Lists and
parameter maps are replaced as a whole rather than merged. Run constraints remain
immutable: an override changing persisted constraints is rejected on resume.
Unknown/duplicate keys, invalid types, and unsupported values fail before
initialization. Loading YAML requires the existing PyYAML dependency from the
docking extra. For `initialize_run`, use its own CLI settings such as `output`
and `agent_model`; `run`, `workspace_root`, and `model` belong to `isolated-run`.

## Fixed CReM constraints

`initialize_run` and `isolated-run` accept these optional run constraints alongside
the existing `--crem-db` and `--crem-set`:

```bash
--crem-db /path/to/v2.db \
--crem-set chembl33_sa25_noalerts \
--crem-radius 4 \
--crem-parameters '{"grow":{"min_atoms":2,"max_atoms":4,"min_freq":5},"mutate":{"min_size":1,"max_size":5}}'
```

The database/set, fixed radius, and supplied parameter rules cannot be changed
on resume. The service enforces them for every compatibility query, generation
operation, and multistep path. `inspect_run_state.crem_constraints.fixed_parameters`
exposes these rules to the agent. Unspecified parameters remain agent-selectable.

Scalar values and single-element lists fix a parameter. Longer lists let the
agent explicitly choose one allowed value per request, for example:

```yaml
crem_parameters:
  grow:
    min_atoms: [1, 2, 3]  # Agent must choose one; values outside this list fail.
    max_atoms: [5]        # Fixed at 5; inherited if omitted from a request.
    min_freq: 10          # Also fixed.
```

The service never chooses from a multi-value list on the agent's behalf. Empty
lists and invalid choices fail validation. Chosen minimum/maximum values must
remain compatible, and product/path provenance records concrete selected values.
For native range parameters `link.dist` and `make_cycle.ring_size`, a bare array
such as `[5, 8]` retains its range meaning. Use `ring_size: {choices: [5, 6]}` to
offer discrete alternatives; this explicit form also works for scalar parameters.

For a single fixed value, for example:

```bash
--crem-radius 3 --crem-parameters '{"grow":{"min_atoms":3}}'
```

The agent must use radius 3 and `grow.min_atoms=3`, but may choose a compatible
`max_atoms` (for example, 5), `min_freq`, and other unspecified scientific
parameters. Parameters for other operations remain agent-selectable too.

Without `--crem-radius`, the agent still chooses radii 3–5. Seeds come from the
lowest allowed radius (3 by default, 4 in this example). `min_atoms`/`max_atoms`
bound added/linker atoms for grow/link/make_cycle; mutate's `min_size`/`max_size`
bound the replaced fragment. These settings do not filter seed size. Specify
compatible minimum/maximum values in requests. If only a minimum is fixed, the
agent may choose a compatible maximum; omitting it uses the upstream default,
and an incompatible default is rejected clearly. Other scientific CReM keyword
arguments, including fragment-property filters such as `mw` and `logp`, may be
supplied per operation. CReM validates those names against its database; ordinary
parameter errors are returned as structured feedback. For a property interval use
`mw: {range: [100, 200]}`; `mw: [100, 200]` instead offers two discrete choices.
Callbacks, database overrides, and deterministic controls remain reserved.
Administrator manifests can use `radius_min`, `radius_max`, and `crem_parameters`.

Mutate defaults to `replace_cycles: partial_exo`. The agent may select another
supported mode unless a run constraint fixes or limits it. The effective mode is
recorded in generated-product/path provenance. Other operations keep their defaults.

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

`--max-successful-dockings` is a completion target as well as a hard upper bound.
Runs terminate with `BUDGET_EXHAUSTED`, `NO_VALID_ACTIONS` when no valid chemistry
remains, or `ERROR` for an unrecoverable failure. A satisfactory score or diminishing
returns does not justify stopping early. See [semantics](docs/semantics.md#termination).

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
