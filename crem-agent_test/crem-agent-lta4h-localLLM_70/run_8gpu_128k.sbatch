#!/usr/bin/env bash
#SBATCH --job-name=crem-qwen38-8gpu-128k
#SBATCH --gpus=8
#SBATCH --cpus-per-task=32
#SBATCH --time=01:00:00
#SBATCH --output=/mnt/proj3/open-37-62/anikonenko/crem-AI-agent/crem-agent_test/crem-agent-lta4h-localLLM_70/logs/%x-%j.out
#SBATCH --error=/mnt/proj3/open-37-62/anikonenko/crem-AI-agent/crem-agent_test/crem-agent-lta4h-localLLM_70/logs/%x-%j.err

set -euo pipefail

PACKAGE_ROOT=/mnt/proj3/open-37-62/anikonenko/crem-AI-agent/crem-agent_test/crem-agent-lta4h-localLLM_70
VLLM_ENV=/mnt/proj3/open-37-62/anikonenko/conda-envs/qwen38-vllm
CREM_ENV=/mnt/proj3/open-37-62/anikonenko/conda-envs/crem-agent-molgpka
RUN_STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
RUN_ID="lta4h-localLLM-70-8gpu-128k-${SLURM_JOB_ID}-${RUN_STAMP}"
SERVER_LOG="$PACKAGE_ROOT/logs/vllm-8gpu-128k-${SLURM_JOB_ID}.log"
MONITOR_LOG="$PACKAGE_ROOT/monitor/lta4h-localLLM-70-8gpu-128k-${SLURM_JOB_ID}-${RUN_STAMP}-gpu-system.csv"
RUN_LOG="$PACKAGE_ROOT/logs/crem-8gpu-128k-${SLURM_JOB_ID}.log"
SERVER_PID=''
MONITOR_PID=''

cleanup() {
  [[ -n "$MONITOR_PID" ]] && kill "$MONITOR_PID" 2>/dev/null || true
  [[ -n "$SERVER_PID" ]] && kill "$SERVER_PID" 2>/dev/null || true
  wait "$MONITOR_PID" 2>/dev/null || true
  wait "$SERVER_PID" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

mkdir -p "$PACKAGE_ROOT/logs" "$PACKAGE_ROOT/monitor"
exec > >(tee "$RUN_LOG") 2>&1
export CUDA_VISIBLE_DEVICES=0,1,2,3,4,5,6,7
export MAX_MODEL_LEN=131072
export LOCAL_MAX_CONTEXT_TOKENS=131072
export ROLLOVER_CONTEXT_SIZE=118784

nvidia-smi
"$VLLM_ENV/bin/python" - <<'PY'
import torch
assert torch.cuda.is_available(), "CUDA is unavailable"
assert torch.cuda.device_count() == 8, f"expected 8 GPUs, got {torch.cuda.device_count()}"
for i in range(8):
    p = torch.cuda.get_device_properties(i)
    print(i, p.name, round(p.total_memory / 1024**3, 2), "GiB")
PY

"$PACKAGE_ROOT/start_vllm_8gpu.sh" >"$SERVER_LOG" 2>&1 &
SERVER_PID=$!

for _ in $(seq 1 180); do
  if curl --fail --silent http://127.0.0.1:8000/v1/models >/dev/null; then
    break
  fi
  if ! kill -0 "$SERVER_PID" 2>/dev/null; then
    tail -200 "$SERVER_LOG" >&2
    exit 1
  fi
  sleep 2
done
curl --fail --silent http://127.0.0.1:8000/v1/models >/dev/null

"$VLLM_ENV/bin/python" - <<'PY'
import json
import urllib.request
schema={"type":"object","additionalProperties":False,"required":["action","command","message","timeout_seconds"],"properties":{"action":{"type":"string","enum":["command","yield"]},"command":{"type":"string"},"message":{"type":"string"},"timeout_seconds":{"type":"integer","minimum":1,"maximum":360}}}
payload={"model":"qwen3.8-27b","messages":[{"role":"system","content":"Respond with exactly one JSON object matching the supplied schema."},{"role":"user","content":"Return action=yield, an empty command, message=preflight, and timeout_seconds=30."}],"max_tokens":128,"temperature":0,"response_format":{"type":"json_schema","json_schema":{"name":"crem_agent_action","strict":True,"schema":schema}}}
request=urllib.request.Request('http://127.0.0.1:8000/v1/chat/completions', data=json.dumps(payload).encode(), headers={'Content-Type':'application/json'}, method='POST')
with urllib.request.urlopen(request, timeout=900) as response:
    result=json.load(response)
value=json.loads(result['choices'][0]['message']['content'])
assert value == {'action':'yield','command':'','message':'preflight','timeout_seconds':30}, value
print('strict JSON-schema preflight: passed')
PY

/mnt/proj1/open-35-19/anikonenko/miniconda3/bin/psutil-monitor --interval 1 --gpu --csv "$MONITOR_LOG" &
MONITOR_PID=$!

export CREM_AGENT_BIN="$CREM_ENV/bin/crem-agent"
export PATH="$CREM_ENV/bin:$PATH"
export RUN_ID
"$PACKAGE_ROOT/run_crem_agent_70.sh"
