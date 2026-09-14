# Test input and run-directory layout

The example launcher expects one repository checkout and five readable scientific
inputs. They may live anywhere; they do not need to be copied into the run directory:

```text
<agent-repo>/
  v2.db                              # selected CReM database

<target-root>/
  config_qvina.yml                   # frozen docking configuration
  grid.txt                           # docking box/setup
  3FUK/A/3fuk_protein.pdbqt           # docking receptor
  3FUK/A/3fuk_protein_H.pdb           # hydrogenated protein for analysis/ProLIF
```

`reference_ligand.smi` is intentionally not used by this test. The launcher only
reads the source inputs and exposes them read-only inside Bubblewrap.

On a new node, install or activate the environment before running:

```bash
cd /path/to/crem-AI-agent
conda env create -f env_molgpka.yml       # once, if crem-agent is not installed
conda activate crem-agent-molgpka
command -v crem-agent
command -v bwrap
unshare --user --map-root-user true
```

The last command must succeed. If it fails, do not use `--local-dev` or weaken the
isolation. Claude subscription authentication must already be available to the invoking
user; no API key or manual credential copy is needed.

Set the paths before running:

```bash
export REPO_ROOT=/path/to/crem-AI-agent
export PROJECT_ROOT=/path/to/target-project
export TARGET_ROOT="$PROJECT_ROOT/targets_crem-pharm/LTA4H-P09960"
export TARGET_DIR="$TARGET_ROOT/3FUK/A"
export CREM_DB="$REPO_ROOT/v2.db"
export DOCKING_CONFIG="$TARGET_ROOT/config_qvina.yml"
export RECEPTOR="$TARGET_DIR/3fuk_protein.pdbqt"
export PROTEIN_H="$TARGET_DIR/3fuk_protein_H.pdb"
export GRID="$TARGET_ROOT/grid.txt"
```

Use a separate output root for each machine or job:

```bash
export OUTPUT_ROOT=/path/to/crem-agent-test
export WORKSPACE_ROOT="$OUTPUT_ROOT/workspace"
export STATE_ROOT="$OUTPUT_ROOT/state"
export RUN_ID=lta4h-claude-sonnet-50-b5-r0
```

Run from the repository checkout:

```bash
cd "$REPO_ROOT"
bash ./example/run_claude_sonnet_70.sh
```

The launcher creates these paths automatically:

```text
$OUTPUT_ROOT/workspace/crem-agent-$RUN_ID/  # disposable Bubblewrap workspace
$STATE_ROOT/$RUN_ID/                        # persistent authoritative state and logs
```

For the example values above, the disposable run directory is named:

```text
crem-agent-lta4h-claude-sonnet-50-b5-r0
```

Do not create or populate the workspace manually. Keep `v2.db` and all scientific
inputs at their original locations. Use the same `RUN_ID` to resume; use a new ID for a
fresh test. The invoking environment must provide `crem-agent`, Claude subscription
authentication, an executable `bwrap`, and working unprivileged user namespaces.
