# MetaCentrum OpenAI-compatible models

Remote HTTPS access is optional and uses the existing isolated `local` agent transport.
It does not require a relay, new dependencies, or changes to scientific tools. Existing
HTTP loopback configurations retain their defaults, vLLM request fields, and provider
metadata format. Production runs still require Bubblewrap filesystem isolation.

The service endpoint is `https://llm.ai.e-infra.cz/v1`. Keep the API key in an
operator-owned file outside the agent workspace and use `--local-api-key-file`.
The launcher passes the key privately to the provider client; it is removed from
the command environment and is not recorded in run provenance. HTTPS certificate
and hostname verification remain enabled, and redirects are rejected.
For HTTPS local providers, the launcher's default CA bundle, when available, is
mounted read-only at a stable sandbox path so relocating a Conda environment does
not lose those trust roots.

Official service documentation:
[API access](https://docs.cerit-sc.cz/en/docs/ai-as-a-service/ai-api) and
[models and availability](https://docs.cerit-sc.cz/en/docs/ai-as-a-service/chat-ai).
Query the live model list before choosing an exact model ID. Availability and aliases
can change; record the exact requested and reported model for each experiment.

## Optional settings

- `--local-timeout SECONDS` defaults to `10800` (3 hours) per provider HTTP request,
  including preflight requests. This is not a total run or scheduler wall-time limit;
  supply an explicit value to override it.

- `--no-local-progress-reminders` on `run` or `isolated-run` disables the experimental
  typed-mode advisory policy for a fresh comparison. The current default is preserved;
  see [progress reminders](local-vllm.md#experimental-typed-tool-actions) for resume behaviour.
- `--local-tool-mode structured-tool` enables experimental typed scientific tool
  actions alongside shell commands and yield actions, through the same authenticated
  scientific RPC boundary. The default `structured-command` retains the existing
  interface and provenance. The mode is recorded in immutable provider provenance
  and forwarded through isolated preflight and launch; initialization and resume
  must use the same mode. This option is local-provider-only and does not change
  limits, reasoning settings, rollover thresholds, or recovery caps. Small live syntax
  probes exercised typed mode on 2026-10-26; a disposable pilot remains necessary
  before campaign use.
  A tool action contains `action: "tool_call"`, `tool`, `params` (a JSON object),
  `message`, and `timeout_seconds`, with no `command` field. The runner validates
  parameters and passes them through existing CLI stdin (`--json-file -`), retaining
  command timeout and session-authorized RPC behavior. This is structured JSON
  output, not the endpoint's native functions/tools API; see the
  [typed action example](local-vllm.md#experimental-typed-tool-actions).
- `--local-backend metacentrum --local-thinking off` explicitly sends
  `chat_template_kwargs: {"thinking": false}`; `on` sends `true`. Omit the option
  to retain existing behavior. Do not combine it with `--effort` or
  `--local-reasoning-api`: precedence is not established. The setting is recorded
  in immutable provider provenance and forwarded through isolation. It does not
  change context/output limits, rollover, or recovery caps. Validate the exact
  endpoint/model with preflight and a disposable pilot; acceptance alone does not
  prove the control is honored, and disabling thinking may affect scientific quality.
- `--local-allow-remote` permits HTTPS endpoints and records that opt-in and the real
  endpoint in immutable provider provenance. External plain HTTP remains rejected.
- `--local-reasoning-api openai --effort low` sends standard `reasoning_effort`
  independently of backend provenance. It omits the vLLM-specific `include_reasoning`
  field. The client still ignores and never archives private reasoning text. Without
  this option, existing vLLM reasoning requests remain unchanged.
- `--local-preflight-max-output-tokens N` explicitly sets the preflight output
  allowance within `--local-max-output-tokens`. Otherwise the old default applies:
  128 tokens, or the configured output allowance when reasoning effort is enabled.
- `--local-preflight-multiturn` adds two structured requests: a command proposal for
  printing nested JSON and a follow-up after a simulated successful command result.
  It checks the action schema and conversation continuation, not shell quoting,
  command execution, or whether the command prints the requested JSON. It never
  executes the model's command or mutates a scientific run; command correctness
  remains a pilot-run validation gate.

Every preflight response must report the same model name. That name may differ
from the requested alias; inconsistent reported names fail with `MODEL_CHANGED`
in the preflight failure categories.

Larger output allowances can increase latency and token usage, particularly for
reasoning models. The service may reject or ignore a reasoning setting; a successful
request alone does not prove that the requested reasoning budget was honored.
Failures remain explicit, with no automatic request retry, JSON repair, or free-text
fallback. A preflight cannot establish campaign reliability or scientific quality.

## Small LTA4H pilot

Use the existing target inputs and frozen docking configuration. This example requests
three seed dockings plus ten successful generated-molecule dockings in batches of at
most five. The preflight samples three simple responses and one command/result exchange;
this is a small functional check, not the default 100-sample acceptance gate.

```bash
crem-agent isolated-run \
  --run lta4h-metacentrum-gptoss-10-r0 \
  --workspace-root /path/to/disposable-work \
  --state-root /path/to/service-runs \
  --crem-db /path/to/v2.db \
  --backend qvina \
  --docking-config /path/to/lta4h_config_qvina.yml \
  --receptor /path/to/3fuk_protein.pdbqt \
  --protein-h /path/to/3fuk_protein_H.pdb \
  --agent local --model gpt-oss-120b \
  --local-base-url https://llm.ai.e-infra.cz/v1 \
  --local-allow-remote \
  --local-api-key-file /path/to/operator-api-key \
  --local-backend metacentrum \
  --local-reasoning-api openai --effort low \
  --local-max-context-tokens 65536 \
  --local-max-output-tokens 16384 \
  --local-preflight-samples 3 \
  --local-preflight-max-output-tokens 4096 \
  --local-preflight-multiturn \
  --rollover-context-size 32768 \
  --rollover-provider-requests 20 \
  --session-rollover-every 1 \
  --n-seeds 3 --max-successful-dockings 10 --max-dock-batch 5 --ncpu 4
```

For another model, create a new run ID and use its exact live model ID. Inspect measured
usage and behavior before tuning output or context limits. Changing endpoint, reasoning,
or preflight settings on an existing run is rejected; resume using the original settings.
Existing immutable-source checks also still apply: an older run needs its original
service/runtime source, even when the provider's default configuration is compatible.

## Functional checks — 2026-10-03

Direct HTTPS preflights used one simple action plus the two-request simulated
command/result exchange, with a 4096-token output allowance. These are small
compatibility checks, not reliability or model-quality benchmarks.

| Model | Low | Medium | High |
| --- | --- | --- | --- |
| `gpt-oss-120b` | Passed | Passed | Passed |
| `deepseek-v4.1-flash` | Passed | `REASONING_UNSUPPORTED` | Passed |

GPT-OSS reported zero reasoning tokens at every effort, despite increasing output
token counts. Do not infer that effort was honored or that higher effort improved
quality. DeepSeek reported reasoning usage, but those counts also do not establish
the effectiveness of a particular setting.

Fresh isolated LTA4H pilots used three seeds, a ten-generated-docking budget,
65536 context tokens, 16384 output tokens, and unchanged scientific tools:

- GPT-OSS medium docked all three seeds, then stopped on a provider HTTP 500 before
  generating candidates. Its nonterminal state was preserved; no automatic retry
  or fallback was performed.
- DeepSeek high completed both five-candidate iterations and stopped with
  `BUDGET_EXHAUSTED`: 3/3 seeds and 10/10 generated molecules successfully docked,
  with no pending molecules or active provider sessions. Completed-iteration
  rollover and four context-triggered continuation checkpoints were exercised.
  Its best docking score was -8.0 versus -7.2 for the best seed, not evidence of
  experimental activity.

The successful high-effort pilot took approximately 13 minutes and 20 seconds and
reported 163 successful provider requests, 1,669,589 cumulative input tokens,
71,579 completion tokens, and 43,011 reasoning tokens. These exclude preflight and
include repeated input context; they are not a billing or cache-adjusted estimate.
High effort is therefore not an established cost-effective default. A successful
small pilot supports further controlled testing, not unattended campaign reliability.

## Typed-action experiments — 2026-10-26

Live syntax probes exercised the optional mode on DeepSeek (thinking on) and GPT-OSS
(low effort). These synthetic proposals execute no tools and assess no scientific
choices. The probes exposed a guided-decoder regex issue: `pattern: "\\S"` forced
one-character rationales/event keys on this endpoint. The final schema uses
`minLength: 1`, with authoritative service validation; two subsequent DeepSeek probes
preserved the full requested rationale and generation event key exactly.

Fresh DeepSeek pilots on 2026-10-27 completed 5 and then 30 generated dockings
with thinking enabled, 131072 context tokens, 32768 output tokens, 3 seeds, and
batches of at most 5. The 30-molecule pilot completed six iterations in approximately
45 minutes, recovered twice from hard-context refusal, and ended normally at
`BUDGET_EXHAUSTED`. Database checks found no pending molecules, duplicate molecule
SMILES, or duplicate candidate-token bindings. It reported 11,220,334 cumulative input
tokens and 125,299 output tokens, including 78,567 reasoning tokens; this is not a
billing/cache-adjusted estimate. A fresh 100-molecule pilot is a separate scale-up
experiment; its outcome is not established by the smaller runs.

These functional results support continued testing, not unattended campaign reliability
or scientific validation. The review identified hypothesis/conclusion mismatches and
repeated help reads after recovery; no scientific policy was changed for the scale-up.
