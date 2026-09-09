#!/usr/bin/env bash
# Reproducible local/cluster launcher for the LTA4H Claude Sonnet smoke test.
# No PBS setup or reference ligand is required.
set -euo pipefail

REPO_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
TARGET_ROOT="${TARGET_ROOT:-/home/sany/Workspace/Projects/articles/crem-opt/crem-pharm_targets/prepare_targets/targets_crem-pharm/LTA4H-P09960}"
TARGET_DIR="${TARGET_DIR:-$TARGET_ROOT/3FUK/A}"
OUTPUT_ROOT="${OUTPUT_ROOT:-/home/sany/Workspace/Projects/articles/crem_opt_git/crem-agent-test}"
STATE_ROOT="${STATE_ROOT:-$OUTPUT_ROOT/state}"
WORKSPACE_ROOT="${WORKSPACE_ROOT:-$OUTPUT_ROOT/workspace}"
RUN_ID="${RUN_ID:-lta4h-claude-sonnet-70-$(date -u +%Y%m%dT%H%M%SZ)}"
CREM_DB="${CREM_DB:-$REPO_ROOT/v2.db}"
DOCKING_CONFIG="${DOCKING_CONFIG:-$REPO_ROOT/example/lta4h_config_qvina.yml}"

export RUN_ID OUTPUT_ROOT STATE_ROOT WORKSPACE_ROOT CREM_DB DOCKING_CONFIG TARGET_ROOT TARGET_DIR
exec bash "$REPO_ROOT/example/run_claude_sonnet_70.sh"
