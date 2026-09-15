# LTA4H local-LLM 70-molecule test

Prepared only; neither script has been run.

The package uses the tested local server configuration:

- BF16 `Qwen/Qwen3.8-27B`
- vLLM 0.29.0
- 8 GPUs with tensor parallelism 8
- model ID `qwen3.8-27b`
- loopback API `http://127.0.0.1:8000/v1`
- 131,072-token server context, with rollover at 118,784 tokens

Inputs remain in place and are not copied. The selected LTA4H inputs are:

- target: `/mnt/proj1/open-35-19/anikonenko/gencrem/crem-opt_run/targets_crem-pharm/LTA4H-P09960`
- docking configuration: `/mnt/proj1/open-35-19/anikonenko/gencrem/saturn_run/targets_crem-pharm_runs/LTA4H-P09960/config_qvina.yml`
- CReM DB: `/mnt/proj3/open-37-62/anikonenko/v2.db`

Override `CREM_DB` only when intentionally selecting another CReM database. The script
does not copy or mount a reference ligand.

On an 8-GPU compute node, in separate shells after activating the relevant
environments:

```bash
bash crem-agent_test/crem-agent-lta4h-localLLM_70/start_vllm_8gpu.sh
```

Wait for vLLM readiness, then:

```bash
conda activate crem-agent-molgpka
bash crem-agent_test/crem-agent-lta4h-localLLM_70/run_crem_agent_70.sh
```

The runner verifies Bubblewrap, a user namespace, source files, and `/v1/models`
before it creates state. It uses persistent state in `state/lta4h-localLLM-70`; rerun
with the same `RUN_ID` to resume. No `--local-dev` fallback is present.

The local context rollover threshold is 118,784 tokens, retaining 12,288 tokens for a
bounded tool result plus the requested 4,096-token reply inside the 131,072-token model
context. Override `MAX_MODEL_LEN`, `LOCAL_MAX_CONTEXT_TOKENS`, or
`ROLLOVER_CONTEXT_SIZE` only together when deliberately testing another context size.
