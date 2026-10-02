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

For a short test without planned session rollover, start a **new** run with:

```bash
NO_SESSION_ROLLOVER=1 bash ./example/run_lta4h_claude_sonnet_70.sh
```

This sets `--no-session-rollover`, `--rollover-context-size 0`, and
`--rollover-provider-requests 0`. The first flag disables completed-iteration
rollover; the others disable mid-iteration rollover triggers. The rollover policy
cannot be changed when resuming an existing run. The provider's own context limit
still applies, so use this only when the run is expected to fit in one session.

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
