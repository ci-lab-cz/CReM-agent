#!/usr/bin/env bash
# Run a local, isolated Claude Sonnet smoke test for LTA4H.
#
# The script needs no PBS setup.  It creates the disposable Bubblewrap workspace
# below OUTPUT_ROOT and keeps resumable service state below STATE_ROOT.  Set
# DOCKING_CONFIG to the frozen QVina configuration for this target before running.
set -euo pipefail

REPO_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
PROJECT_ROOT="${PROJECT_ROOT:-/home/sany/Workspace/Projects/articles/crem-opt}"
TARGET_ROOT="${TARGET_ROOT:-$PROJECT_ROOT/crem-pharm_targets/prepare_targets/targets_crem-pharm/LTA4H-P09960}"
TARGET_DIR="${TARGET_DIR:-$TARGET_ROOT/3FUK/A}"

OUTPUT_ROOT="${OUTPUT_ROOT:-/home/sany/Workspace/Projects/articles/crem_opt_git/crem-agent-test}"
STATE_ROOT="${STATE_ROOT:-$OUTPUT_ROOT/state}"
WORKSPACE_ROOT="${WORKSPACE_ROOT:-$OUTPUT_ROOT/workspace}"
RUN_ID="${RUN_ID:-lta4h-claude-sonnet-70}"
MODEL="${MODEL:-sonnet}"
NO_SESSION_ROLLOVER="${NO_SESSION_ROLLOVER:-1}"

CREM_DB="${CREM_DB:-$REPO_ROOT/v2.db}"
DOCKING_CONFIG="${DOCKING_CONFIG:-$TARGET_ROOT/config_qvina.yml}"
RECEPTOR="${RECEPTOR:-$TARGET_DIR/3fuk_protein.pdbqt}"
PROTEIN_H="${PROTEIN_H:-$TARGET_DIR/3fuk_protein_H.pdb}"
GRID="${GRID:-$TARGET_ROOT/grid.txt}"
BWRAP="${BWRAP:-/usr/bin/bwrap}"

die() {
  echo "run_claude_sonnet_70: $*" >&2
  exit 2
}

require_file() {
  [[ -f "$1" && -r "$1" ]] || die "required readable file not found: $1"
}

require_file "$CREM_DB"
require_file "$DOCKING_CONFIG"
require_file "$RECEPTOR"
require_file "$PROTEIN_H"
require_file "$GRID"
[[ -x "$BWRAP" ]] || die "Bubblewrap is not executable: $BWRAP"
[[ "$NO_SESSION_ROLLOVER" == 0 || "$NO_SESSION_ROLLOVER" == 1 ]] || \
  die "NO_SESSION_ROLLOVER must be 0 or 1"

if [[ -n "${CREM_AGENT_BIN:-}" ]]; then
  [[ -x "$CREM_AGENT_BIN" ]] || die "CREM_AGENT_BIN is not executable: $CREM_AGENT_BIN"
  CREM_AGENT_CMD=("$CREM_AGENT_BIN")
elif command -v crem-agent >/dev/null 2>&1; then
  CREM_AGENT_CMD=("$(command -v crem-agent)")
elif command -v conda >/dev/null 2>&1 && conda run -n crem-agent-analysis python -m crem_agent.cli --help >/dev/null 2>&1; then
  # The analysis environment contains the source checkout and its runtime
  # dependencies, even when no console-script entry point was installed.
  CREM_AGENT_CMD=(conda run -n crem-agent-analysis env "PYTHONPATH=$REPO_ROOT/src" python -m crem_agent.cli)
elif command -v conda >/dev/null 2>&1 && conda run -n crem-agent python -m crem_agent.cli --help >/dev/null 2>&1; then
  CREM_AGENT_CMD=(conda run -n crem-agent env "PYTHONPATH=$REPO_ROOT/src" python -m crem_agent.cli)
else
  die "crem-agent not found; activate the crem-agent environment or set CREM_AGENT_BIN"
fi

mkdir -p "$OUTPUT_ROOT" "$STATE_ROOT" "$WORKSPACE_ROOT"

echo "Starting isolated Claude Sonnet test: run=$RUN_ID budget=70 seeds=10 batch=10"
echo "Persistent state: $STATE_ROOT/$RUN_ID"
echo "Disposable workspace: $WORKSPACE_ROOT"

if [[ "$NO_SESSION_ROLLOVER" == 1 ]]; then
  ROLLOVER_ARGS=(--no-session-rollover --rollover-context-size 0 --rollover-provider-requests 0)
else
  ROLLOVER_ARGS=(--session-rollover-every 1)
fi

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
  --agent claude \
  --model "$MODEL" \
  --effort low \
  --n-seeds 10 \
  --max-successful-dockings 70 \
  --max-dock-batch 10 \
  "${ROLLOVER_ARGS[@]}"
