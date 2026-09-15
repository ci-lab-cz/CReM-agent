#!/usr/bin/env bash
# Run or resume the isolated 70-molecule LTA4H test against a local vLLM server.
set -euo pipefail

REPO_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
PACKAGE_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_ROOT="${SOURCE_ROOT:-/mnt/proj1/open-35-19/anikonenko/gencrem}"

TARGET_ROOT="${TARGET_ROOT:-$SOURCE_ROOT/crem-opt_run/targets_crem-pharm/LTA4H-P09960}"
TARGET_DIR="${TARGET_DIR:-$TARGET_ROOT/3FUK/A}"
CREM_DB="${CREM_DB:-/mnt/proj3/open-37-62/anikonenko/v2.db}"
DOCKING_CONFIG="${DOCKING_CONFIG:-$SOURCE_ROOT/saturn_run/targets_crem-pharm_runs/LTA4H-P09960/config_qvina.yml}"
RECEPTOR="${RECEPTOR:-$TARGET_DIR/3fuk_protein.pdbqt}"
PROTEIN_H="${PROTEIN_H:-$TARGET_DIR/3fuk_protein_H.pdb}"
GRID="${GRID:-$TARGET_ROOT/grid.txt}"

OUTPUT_ROOT="${OUTPUT_ROOT:-$PACKAGE_ROOT}"
STATE_ROOT="${STATE_ROOT:-$OUTPUT_ROOT/state}"
WORKSPACE_ROOT="${WORKSPACE_ROOT:-$OUTPUT_ROOT/workspace}"
RUN_ID="${RUN_ID:-lta4h-localLLM-70}"
BWRAP="${BWRAP:-$(command -v bwrap || true)}"

MODEL="${MODEL:-qwen3.8-27b}"
LOCAL_BASE_URL="${LOCAL_BASE_URL:-http://127.0.0.1:8000/v1}"
LOCAL_BACKEND="${LOCAL_BACKEND:-vllm}"
LOCAL_BACKEND_VERSION="${LOCAL_BACKEND_VERSION:-0.29.0}"
LOCAL_MAX_CONTEXT_TOKENS="${LOCAL_MAX_CONTEXT_TOKENS:-131072}"
# Preserve 12,288 tokens for one bounded tool result plus the 4,096-token reply.
ROLLOVER_CONTEXT_SIZE="${ROLLOVER_CONTEXT_SIZE:-118784}"

die() { echo "run_crem_agent_70: $*" >&2; exit 2; }
require_file() { [[ -f "$1" && -r "$1" ]] || die "required readable file not found: $1"; }

require_file "$CREM_DB"
require_file "$DOCKING_CONFIG"
require_file "$RECEPTOR"
require_file "$PROTEIN_H"
require_file "$GRID"
[[ -n "$BWRAP" && -x "$BWRAP" ]] || die "bwrap is not executable; activate the CReM-agent environment or set BWRAP"
if [[ -n "${CREM_AGENT_BIN:-}" ]]; then
  [[ -x "$CREM_AGENT_BIN" ]] || die "CREM_AGENT_BIN is not executable: $CREM_AGENT_BIN"
else
  command -v crem-agent >/dev/null 2>&1 || die "crem-agent not found; activate crem-agent-molgpka or set CREM_AGENT_BIN"
fi

# Do this before creating authoritative run state; do not use --local-dev on failure.
unshare --user --map-root-user true || die "unprivileged user namespaces are unavailable"
curl --fail --silent --show-error "$LOCAL_BASE_URL/models" >/dev/null || die "local model endpoint unavailable: $LOCAL_BASE_URL/models"

mkdir -p "$OUTPUT_ROOT" "$STATE_ROOT" "$WORKSPACE_ROOT"

CREM_AGENT_CMD=("${CREM_AGENT_BIN:-$(command -v crem-agent)}")
exec "${CREM_AGENT_CMD[@]}" isolated-run \
  --run "$RUN_ID" \
  --workspace-root "$WORKSPACE_ROOT" \
  --state-root "$STATE_ROOT" \
  --bwrap "$BWRAP" \
  --crem-db "$CREM_DB" \
  --backend qvina \
  --docking-config "$DOCKING_CONFIG" \
  --receptor "$RECEPTOR" \
  --protein-h "$PROTEIN_H" \
  --input "grid.txt=$GRID" \
  --agent local \
  --model "$MODEL" \
  --local-base-url "$LOCAL_BASE_URL" \
  --local-backend "$LOCAL_BACKEND" \
  --local-backend-version "$LOCAL_BACKEND_VERSION" \
  --local-max-context-tokens "$LOCAL_MAX_CONTEXT_TOKENS" \
  --local-max-output-tokens 4096 \
  --rollover-context-size "$ROLLOVER_CONTEXT_SIZE" \
  --n-seeds 10 \
  --max-successful-dockings 70 \
  --max-dock-batch 10
