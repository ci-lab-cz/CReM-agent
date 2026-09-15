#!/usr/bin/env bash
# Start the tested BF16 Qwen3.8 server on an 8-GPU allocation.
set -euo pipefail

ENV_DIR="${VLLM_ENV:-/mnt/proj3/open-37-62/anikonenko/conda-envs/qwen38-vllm}"
MODEL_DIR="${MODEL_DIR:-/mnt/proj3/open-37-62/anikonenko/models/Qwen3.8-27B}"
CUDA_VISIBLE_DEVICES="${CUDA_VISIBLE_DEVICES:-0,1,2,3,4,5,6,7}"
TENSOR_PARALLEL_SIZE="${TENSOR_PARALLEL_SIZE:-8}"
MAX_MODEL_LEN="${MAX_MODEL_LEN:-131072}"
export CUDA_VISIBLE_DEVICES
export PATH="$ENV_DIR/lib/python3.12/site-packages/nvidia/cu13/bin:$ENV_DIR/bin:$PATH"
export LD_LIBRARY_PATH="$ENV_DIR/lib/python3.12/site-packages/nvidia/cu13/lib:$ENV_DIR/lib:${LD_LIBRARY_PATH:-}"

# Required on this cluster: FlashInfer's JIT CUDA compiler and headers mismatch.
export VLLM_USE_FLASHINFER_SAMPLER=0

[[ -x "$ENV_DIR/bin/vllm" ]] || { echo "vLLM executable not found: $ENV_DIR/bin/vllm" >&2; exit 2; }
[[ -f "$MODEL_DIR/config.json" ]] || { echo "model config not found: $MODEL_DIR/config.json" >&2; exit 2; }

exec "$ENV_DIR/bin/vllm" serve "$MODEL_DIR" \
  --served-model-name qwen3.8-27b \
  --host 127.0.0.1 \
  --port 8000 \
  --tensor-parallel-size "$TENSOR_PARALLEL_SIZE" \
  --max-model-len "$MAX_MODEL_LEN" \
  --gpu-memory-utilization 0.90
