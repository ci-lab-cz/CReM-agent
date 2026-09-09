# Claude Sonnet 70-molecule test

This is a local (non-PBS) example using the same test budget as the recent runs:
10 initial seeds, at most 10 dockings per iteration, and 70 successful dockings.
The provider is Claude subscription mode with Sonnet and low effort.

The launcher creates the disposable Bubblewrap workspace and persistent service
state itself. It does not use `sudo`, change permissions, or copy the 44 GB CReM
database. The database is exposed to the isolated agent as a read-only bind.

The supplied LTA4H target tree contains the receptor, hydrogenated protein, grid,
and reference ligand. It does not contain the frozen QVina YAML, so provide that
path explicitly:

```bash
export DOCKING_CONFIG=/path/to/LTA4H-P09960/config_qvina.yml
bash ./example/run_claude_sonnet_70.sh
```

Optional paths can be overridden without editing the script:

```bash
CREM_DB=/path/to/v2.db \
TARGET_ROOT=/path/to/LTA4H-P09960 \
TARGET_DIR=/path/to/LTA4H-P09960/3FUK/A \
OUTPUT_ROOT=/path/to/crem-agent-test \
./example/run_claude_sonnet_70.sh
```

Re-running with the same `RUN_ID` resumes the persistent run. Use a new `RUN_ID`
for a fresh experiment. Progress and backend-error logs are written below
`STATE_ROOT/<run-id>/logs/`; the disposable workspace may be removed after the
run. Network remains available for the subscription client, but filesystem
visibility is limited to the isolated namespace.
