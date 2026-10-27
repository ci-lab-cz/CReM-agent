# Local reasoning models through vLLM

CReM-agent uses its existing local OpenAI-compatible transport for reasoning models.
vLLM owns model loading, Harmony rendering for GPT-OSS, GPU allocation, and server
lifetime. CReM-agent neither imports Harmony nor starts or stops the inference server.

For optional remote HTTPS access, standard reasoning settings on other compatible
providers, and configurable preflight checks, see [MetaCentrum models](metacentrum.md).

## GPT-OSS configuration

Start an operator-managed vLLM server that exposes the exact configured model ID. For
example, serving `openai/gpt-oss-120b` under the short ID used below requires
`--served-model-name gpt-oss-120b`. Choose tensor parallelism and memory settings for the
actual node; they are deliberately not CReM-agent options.

Use this initial agent configuration:

```text
model:             gpt-oss-120b
backend:           vllm
reasoning effort:  low
temperature:       1.0
top-p:             1.0
context:           32768
maximum output:    8192
rollover context:  20480
```

The rollover threshold leaves 8,192 tokens for completion and 4,096 tokens for the
assistant action, command result, and checkpoint prompt that can be appended after the
last measured input. A reasoning-enabled preflight uses the configured output allowance
because hidden reasoning tokens count against it. Non-reasoning local providers retain
the 128-token preflight.

Example production invocation:

```bash
crem-agent isolated-run \
  --run lta4h-gpt-oss-120b-r0 \
  --workspace-root /path/to/disposable-work \
  --state-root /path/to/service-runs \
  --crem-db /path/to/v2.db \
  --backend qvina \
  --docking-config /path/to/config_qvina.yml \
  --receptor /path/to/receptor.pdbqt \
  --protein-h /path/to/protein_h.pdb \
  --agent local \
  --model gpt-oss-120b \
  --local-base-url http://127.0.0.1:8000/v1 \
  --local-backend vllm \
  --effort low \
  --local-max-context-tokens 32768 \
  --local-max-output-tokens 8192 \
  --local-temperature 1.0 \
  --local-top-p 1.0 \
  --rollover-context-size 20480
```

The immutable provider configuration records the backend, endpoint, model, reasoning
effort, context/output limits, sampling values, seed, tool mode, preflight sample count,
the initial structured-output sample result, and optional model hash and backend version.
Resuming with a different effort or any other provider setting is rejected.

Use `low` for the current molecular-search workload. It reached every local campaign
milestone observed in validation while avoiding the substantially larger and more
variable reasoning latency seen with `high`. Reserve `high` for controlled comparisons
or workloads where measurements demonstrate a benefit; the selected effort remains
immutable run provenance.

## Request behavior

### Experimental typed tool actions

For a new local run, add `--local-tool-mode structured-tool` to opt into typed
scientific tool actions alongside shell commands and yield actions. Typed actions
use the same authenticated scientific RPC boundary and validation as CLI calls;
scientific decisions remain with the agent. This avoids requiring shell quoting
for those tool arguments. It does not change context/output limits, reasoning
settings, rollover thresholds, or recovery caps.

The typed JSON action has exactly these fields (no `command` field):

```json
{
  "action": "tool_call",
  "tool": "inspect_run_state",
  "params": {},
  "message": "Inspect authoritative run state",
  "timeout_seconds": 30
}
```

The runner validates the typed parameters and serializes them to the existing
CLI's stdin (`--json-file -`). Calls therefore retain the existing command timeout,
provider-session authorization, and RPC machinery. This uses structured JSON
output, rather than the provider's native functions/tools API.

The default is `--local-tool-mode structured-command`, preserving the existing
action interface and provider provenance. The selected mode is immutable run
provenance; use the same mode for initialization, launch, and resume. The option
applies only to `--agent local` (`--agent-provider local` for `initialize_run`).
Typed mode is experimental. Small live MetaCentrum syntax probes exercised it on
2026-10-26; these do not establish campaign reliability or scientific quality.
Preflight also checks one typed inspection proposal without executing it. Validate
with a fresh disposable pilot before a scientific campaign.

Typed mode currently enables experimental decision-directed reminders after 8 and 16 completed
actions without a recorded seed, candidate-generation, submission, or docking
milestone. At most two reminders are issued until a milestone changes; the allowance
persists in runner state across restart and session rollover. Analysis and hypothesis
records alone do not reset it. These are advisory: there is no 24-action stop, forced
scientific action, or additional retry allowance. Existing context/recovery guards
remain enabled; an operator wall-clock cap must be set separately when desired.
The check uses one read-only run-state query per action, reusing explicit state reads.
Use `--no-local-progress-reminders` on `run` or `isolated-run` to compare behaviour
without this unproven policy. Disabling it skips the extra state reads and new reminder
messages; persisted reminder counters are retained for a later resume with reminders.
Earlier messages stay in an existing conversation, so use a fresh run for a clean comparison.
This is a runner option, not a provider reasoning or scientific configuration change.

The generated schema describes the existing agent-accessible tool parameters and
excludes runner-managed capabilities and test-only docking options. Nested scientific
state and chemistry remain subject to service validation. The initial hard-context
projection conservatively includes the schema payload (approximately 27 KB); check
the measured context and latency rather than assuming a token saving.

For a controlled syntax/usage comparison that executes no generated commands:

```bash
PYTHONPATH=src python example/benchmark_local_actions.py \
  --model deepseek-v4.1-flash --thinking on \
  --api-key-file /path/to/operator-api-key \
  --output /path/to/disposable-results.json
```

This sends six small requests across both modes. The probe uses synthetic fragment
IDs, checks required tool semantics, and allows different non-empty rationale wording.
Its default 4096-token output allowance is specific to this probe, not a campaign
default. It measures neither seed quality nor binding hypotheses.

For `backend=vllm` with reasoning effort enabled, each Chat Completions request adds:

```json
{
  "reasoning_effort": "low",
  "include_reasoning": false
}
```

With the default tool mode, the strict `crem_agent_action` JSON schema remains unchanged. CReM-agent consumes and
archives only the final validated action, bounded usage metadata, and command result. It
does not consume or persist private reasoning.

## Acceptance gate

Before a docking campaign, verify that:

1. `/v1/models` contains the exact configured model ID.
2. Every one of 100 single-turn strict JSON-schema samples succeeds (adjust with
   `--local-preflight-samples N`).
3. A structured assistant action followed by a command result produces another valid
   structured action.
4. Usage includes non-negative `prompt_tokens` and `completion_tokens`.
5. A short disposable run completes several command/result cycles.

Steps 1–4 are part of `isolated-run` preflight and occur before authoritative run state
is created. The gate reports the sampled failure rate and fails closed if any sample
fails. These are independent probes, not retries: a failed request is never repeated.
They measure only the sampled conditions and do not establish that a deployment is
reliable for a campaign: bursty or context-dependent failures still require diagnosis
and remediation in the vLLM deployment.
Empty final content and output-length exhaustion fail closed; reasoning text is never
used as a fallback action.

Every response marked `finish_reason=length` is classified before action parsing,
including a complete-looking JSON action. Safe failure telemetry is archived and the
existing checkpoint/session recovery applies, with at most two recoveries per iteration
by default. Other provider failures retain their existing policy. Local usage summaries
include available failed-request counters, deduplicate request identities, and expose
missing counters through `missing_usage_fields`; missing values are not estimated.

GPT-OSS support in vLLM can also fail intermittently while parsing Harmony structured
output. That is a deployment defect, not prompt-rendering feedback. Upgrade or change
the operator-managed vLLM version or GPT-OSS serving configuration if it occurs;
CReM-agent will not retry requests, fall back to unconstrained parsing, or otherwise
work around it. See the current
[vLLM reasoning-output documentation](https://docs.vllm.ai/en/latest/features/reasoning_outputs/)
and [GPT-OSS recipe](https://github.com/vllm-project/recipes/blob/main/OpenAI/GPT-OSS.md).
