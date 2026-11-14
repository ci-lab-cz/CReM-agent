# Claude Sonnet 70-molecule test

For the supplied LTA4H target, run the self-contained launcher directly:

```bash
bash ./example/run_lta4h_claude_sonnet_70.sh
```

It creates a timestamped fresh run ID. Override `RUN_ID` to resume an existing run.

Run this from a regular login shell or PBS job. The launcher deliberately uses
`/usr/bin/bwrap` (override with `BWRAP=/path/to/bwrap`) and `isolated-run` performs
its own user-namespace preflight. Do not run it from an embedded command environment
that itself forbids unprivileged user namespaces; the test will fail closed before
creating an authoritative run.

Successful isolated runs in this workspace used `/usr/bin/bwrap` with the same launcher
and mount policy. The launcher does not need `sudo` or different Bubblewrap flags, but
the invoking execution context must allow an unprivileged user namespace. A quick
preflight check is:

```bash
unshare --user --map-root-user true
```

If this reports `Operation not permitted`, use an execution context where that check
succeeds. Do not disable isolation or fall back to `--local-dev`; `isolated-run`
intentionally exits before initialization in that situation. An enclosing command
sandbox can deny namespaces even when the host itself permits them.

### Running through Codex automation

When Codex launches this example, use its host execution path
(`sandbox_permissions=require_escalated`) for the launcher itself:

```text
bash ./example/run_lta4h_claude_sonnet_70.sh
```

The ordinary managed command sandbox denies `CLONE_NEWUSER`, so Bubblewrap fails before
the run starts. Host execution is only for the outer `crem-agent isolated-run` process;
the launched Claude process is still confined by the same Bubblewrap mount policy. This
does not use `sudo`, alter host permissions, or weaken the agent filesystem boundary.

This is a local (non-PBS) example using the same test budget as the recent runs:
10 initial seeds, at most 10 dockings per iteration, and 70 successful dockings.
The provider is Claude subscription mode with Sonnet and low effort.

The launcher creates the disposable Bubblewrap workspace and persistent service
state itself. It does not use `sudo`, change permissions, or copy the 44 GB CReM
database. The database is exposed to the isolated agent as a read-only bind.

The supplied LTA4H target tree contains the receptor, hydrogenated protein, and grid.
The reference ligand is intentionally not copied or mounted. The target tree does not
contain the frozen QVina YAML, so provide that path explicitly:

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

## Disposable SQLite lifecycle stress

On an allocated compute node, use the service Python environment and candidate source:

```bash
PYTHONPATH=/path/to/candidate/src python /path/to/candidate/example/sqlite_lifecycle_stress.py \
  --root /local/scratch/NEW-sqlite-test
PYTHONPATH=/path/to/candidate/src python /path/to/candidate/example/sqlite_lifecycle_stress.py \
  --root /persistent/test/NEW-sqlite-test --snapshot-root /local/scratch/NEW-snapshots
```

Each root must be absent. Existing directories are refused; real run databases are never
inputs. Retain the generated `report.json` and synthetic databases for inspection.
The test compares the original WAL/FULL connection policy with scoped-close
DELETE/EXTRA: 120 synthetic state transactions, 360 indexed provider-history events,
240 reads, 20 backups and 20 passive checkpoint requests per policy (a no-op for
rollback mode). It checks source/snapshot integrity and transactional consistency.
Reports include runtime/source identities, errors and elapsed time. Use fresh roots
for repetitions. Neither case opens production databases or repairs historical runs.

For a two-node PBS allocation, also run:

```bash
PYTHONPATH=/path/to/candidate/src python /path/to/candidate/example/sqlite_multinode_smoke.py \
  --root /persistent/test/NEW-two-node-test
```

Request two distinct nodes (`select=2:ncpus=1:mem=1gb`, `place=scatter`). The harness
uses `pbsdsh` only within that allocation to verify cross-node exclusive read/write
blocking, consistent concurrent reads, recovery after an uncommitted writer exits,
and a subsequent committed write. Retain its report and synthetic database.
Run these workloads on compute nodes, never on the login node. Successful synthetic
tests do not prove the cause of historical corruption, physical power-loss safety,
or every scheduler/storage behavior.

Validation on 2026-11-14 used allocated compute nodes only, SQLite 3.53.4:

| Synthetic workload (120 transactions) | WAL/FULL median | DELETE/EXTRA median |
| --- | ---: | ---: |
| Local XFS, three repetitions | 0.270 s | 0.372 s |
| Ceph source, local XFS snapshots, three repetitions | 0.321 s | 1.105 s |

All cases passed integrity and transaction checks (PBS job 20729). The Ceph case
was about 244% slower; synchronization overhead must be considered when interpreting
campaign timing. These are small synthetic workloads, not docking benchmarks.
PBS job 20730 passed two-node checks on `pbs-mom4`/`pbs-mom5`: exclusive reads/writes
blocked, 250 reader checks stayed consistent, an uncommitted writer exited with 17,
normal recovery retained committed version 101, and a subsequent write committed 102.
The original corruption was not reproduced and historical databases were not repaired.
Reports remain in the disposable test roots `sqlite-rollback-verified-4pps1aqc` and
`sqlite-two-node-m8ikzde6` under the cluster's test storage. Early harness attempts
failed because PBS routes child output/status differently from ordinary subprocesses;
the final harness uses explicit child report files and a local worker exit-status wrapper.
