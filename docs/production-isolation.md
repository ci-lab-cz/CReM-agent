# Production Unix-identity isolation

The production boundary is an experimental provenance control, not a hostile
multi-tenant sandbox. It is enforceable only when the service and search agent
run as different Unix identities and an administrator owns the installation.
Direct `AgentService`/`RunRepository` use is intentionally retained for tests,
but same-user mode does **not** enforce this boundary.

## Required identities and permissions

The examples use `search-agent`, `crem-agent-svc`, and a socket-only group
`crem-agent-client`. Adapt account names to the host. An administrator should:

```bash
groupadd --system crem-agent-client
groupadd --system crem-agent-inputs-readers
useradd --system --home-dir /var/lib/crem-agent --shell /usr/sbin/nologin crem-agent-svc
usermod -a -G crem-agent-client search-agent
usermod -a -G crem-agent-client crem-agent-svc
usermod -a -G crem-agent-inputs-readers search-agent
usermod -a -G crem-agent-inputs-readers crem-agent-svc
install -d -o crem-agent-svc -g crem-agent-svc -m 0700 /var/lib/crem-agent/runs
install -d -o crem-agent-svc -g crem-agent-client -m 0750 /var/lib/crem-agent/exports
install -d -o root -g crem-agent-inputs-readers -m 0750 /opt/crem-agent-inputs
```

Install the pinned service environment as root/administrator under
`/opt/crem-agent-service`; make directories non-writable by
`crem-agent-svc`, `search-agent`, group, and other. Canonical large inputs
(the CReM DB and protonation SIF) belong under `/opt/crem-agent-inputs`, owned
by root and group-readable by both identities through the non-writable
`crem-agent-inputs-readers` group, for example mode `0440`.
Receptor and docking files are copied into the private run directory during
initialization. The service records the installed source hash, Git commit, and
dependency provenance through the existing run metadata.

The `search-agent` identity must not have sudo/root, service-manager control,
membership allowing it to become `crem-agent-svc`, write access to the service
environment or `/var/lib/crem-agent`, or access to privileged Docker/Podman
sockets. Its analysis environment and workspace should be separate and freely
writable. Installing RDKit, ProLIF master, MDAnalysis, clustering tools, or new
analysis packages there does not grant authoritative write access.

## Initialize a run as the service administrator

Run creation is deliberately not exposed over RPC. Prepare a JSON manifest
readable by the service identity. It contains `RunConfig` fields except
`output_db`, which the service fixes to `<runs-root>/<run-id>/run.sqlite`:

```json
{
  "crem_db": "/opt/crem-agent-inputs/v2.db",
  "crem_set": "chembl33_sa25_noalerts",
  "docking_backend": "qvina",
  "docking_config": "/srv/run-staging/qvina.yml",
  "receptor": "/srv/run-staging/receptor.pdbqt",
  "protonation": "/opt/crem-agent-inputs/molgpka.sif",
  "agent_provider": "codex",
  "agent_model": "gpt-5.4-mini",
  "seed": 42,
  "max_successful_dockings": 1000,
  "max_dock_batch": 20,
  "compatible_query_timeout_seconds": 360,
  "compatible_query_memory_mb": 8192
}
```

Then initialize under the service identity:

```bash
sudo -u crem-agent-svc /opt/crem-agent-service/bin/crem-agent-server initialize \
  --runs-root /var/lib/crem-agent/runs --run abc123 --manifest /srv/run-staging/run.json
```

The shared CReM fragment database is opened with SQLite `mode=ro&immutable=1`
and `uri=True` for metadata, fragment queries, and all four transformations.
URI filenames are escaped using `Path.as_uri()`. Pinned CReM checks ordinary
filesystem paths and opens additional connections internally, so the adapter
loads its installed implementation in a private namespace with an immutable
SQLite connector; the external package and process-wide SQLite are untouched.
Startup validates the header and rejects nonempty WAL/journal files, unsafe
sidecar types, and orphan SHM files. A zero-byte WAL with SHM is accepted because
it contains no pending transactions. Validation never deletes or repairs sidecars.
An administrator must freeze the complete canonical database before readers
start and leave it unchanged while jobs use it. This promise is essential:
immutable SQLite readers bypass locking and change detection. Existing cheap
identity checks remain in place; no per-query stat or full-file hash is added.

The initializer rejects symlink/non-regular canonical inputs. The CReM DB must
be root/administrator-owned with no filesystem write bits (for example,
root:`crem-agent-svc` mode `0440`); this is checked using the production
`RunStore` default and is not selectable through the manifest or RPC. It copies
the receptor, docking YAML, protein,
protein-setup file, local docking script, and optional seed file before calling
the existing deterministic initializer. The large CReM DB and protonation SIF
remain immutable canonical inputs. The CReM DB records path, device, inode, size,
nanosecond modification/change times, schema version, and selected fragment set
rather than a full-file SHA-256. On resume, the device number may differ across
cluster nodes; the other identity fields must match. Bare docking commands are resolved
through the service administrator's `PATH`; initialization fails if resolution fails.
The resolved absolute executable path, SHA-256, and bounded `--version` output
are stored as dependency provenance. External executables/SIF files must be
administrator-controlled and non-group/other-writable, and their hashes are
reverified before real docking. OCI image references must contain an explicit
`@sha256:` digest. Thus a later `PATH` change or replacement of an external file
cannot silently change the run.

Run creation is atomic. The service holds an exclusive initialization lock and
builds the complete run under a hidden sibling `.init-<run-id>-*` directory.
Run-owned references in SQLite are relative to the run root, and references in
the archived docking YAML are relative to that YAML; external pinned
dependencies alone retain absolute paths. Relative path resolution rejects
absolute paths, traversal, and symlink escape. After metadata, inputs, protocol,
and optional seeds validate, SQLite is checkpointed and closed, files and
directories are synced, and the whole directory is atomically renamed to the
public run ID. Hidden initialization directories are not valid run IDs. A
crash-released lock can be reclaimed, abandoned staging is removed, and any
ordinary failure leaves the final run path nonexistent and retryable.

Initialization also writes a canonical, hashed docking-protocol manifest into
that run's authoritative database. The manifest freezes the complete archived
docking YAML (including box/scoring settings and referenced target/model
files), backend and score direction, protonation dependency, resolved
executable/container, relevant service-package versions, and deterministic
tool source for that run. The service verifies it immediately before every
real `dock_seeds` or `dock_pending` call and fails closed on drift. Those RPC
tools accept no docking configuration or path override.

This policy is deliberately run-scoped. A new run for another target may be
initialized with an entirely different administrator-selected docking
protocol. There is no global approved-script requirement and protocols are not
compared across runs. An existing run's protocol cannot be replaced or
re-frozen through RPC.

## Start and call the service

Install [the systemd example](../deploy/crem-agent-server.service), inspect its
paths and GPU/scheduler requirements, then enable it as administrator. The
service runs non-root, owns the only writable authoritative DB path, and serves
a newline-delimited JSON protocol over `/run/crem-agent/agent.sock`.
The example assumes unprivileged/rootless Apptainer operation. If the local
protonation container requires a setuid Apptainer installation, validate that
deployment separately before relaxing `NoNewPrivileges` or `RestrictSUIDSGID`;
either relaxation weakens the example's privilege floor.

From `search-agent`:

```bash
conda activate crem-agent-analysis
codex login status
crem-agent run --run abc123 --agent codex --model gpt-5.4-mini
```

For a run initialized with `"agent_provider": "claude"`, use `claude auth status
--json` and `crem-agent run --run abc123 --agent claude --model sonnet`. Claude mode
requires `claude.ai` subscription authentication and rejects API/cloud-provider auth.

`crem-agent run` is the normal autonomous interface. The supplied model must equal the
immutable `agent_provider` and `agent_model` recorded during administrator initialization. It launches and
resumes one subscription-authenticated provider session, while the agent itself repeatedly
uses the typed `crem-agent call` operations. Direct calls remain useful for operator
inspection and debugging.

`--run` is the production interface. It cannot select a database path. The
server resolves the run ID, checks the DB is a regular service-owned file with
no group/other write bits, applies an explicit operation allowlist, and
serializes calls for the same run. Separate runs can proceed concurrently.
Linux socket permissions restrict connection to `crem-agent-client`; the systemd
example also uses `--allow-user search-agent` to enforce the connected process UID
through Linux `SO_PEERCRED`. `--allow-uid` is available when numeric deployment IDs
are preferable.

There is no RPC for SQL, Python, shell execution, module import, generic method
reflection, server-side file writes, or service filesystem paths. Target and
interaction tools resolve archived run inputs internally. Candidate submission
still replays and validates CReM provenance in `AgentService`; the OS boundary
does not replace scientific validation.

The launcher itself runs as `search-agent`, never as `crem-agent-svc`. Its agent child
receives an allowlisted environment with the writable analysis environment first on
`PATH`; parent credential variables are not inherited. Subscription files remain
outside run metadata/logs. Codex uses workspace-write sandboxing; Claude uses safe-mode
configuration isolation and noninteractive execution. The OS identity boundary remains
authoritative in both cases. The writable analysis prefix is added explicitly so package installation
does not require write access to the immutable service environment.
does not require write access to the immutable service environment.

Every allowlisted tool also has a centralized required/optional parameter schema.
Missing required fields and every unknown field are rejected before the run is
opened, so a misspelled agent option can never be silently ignored.

The administrator also freezes the time and address-space limits for
`query_compatible_fragments` at initialization. The server executes that exhaustive
read-only CReM inspection in a disposable spawned process. A timeout or memory-limit
failure terminates the worker and returns `QUERY_TOO_BROAD` with elapsed time,
discovered/returned row counts, truncation, termination reason, and suggested query
refinements. Search-agent RPC calls cannot raise or disable these limits. On Linux the
worker uses `RLIMIT_AS`; if that facility is unavailable, timeout isolation remains in
force and successful telemetry reports that the memory limit was not enforced.

The immutable CReM DB should additionally be readable by `search-agent` when arbitrary
analysis is desired (for example through an administrator-managed read-only group or
read-only bind mount), but never writable. `inspect_crem_db` reports its approved path.
The agent may query that DB using scripts in its writable analysis environment and
propose a promising `fragment_row_id` without first calling
`query_compatible_fragments`. This does not bypass chemistry validation:
`apply_crem_operation` verifies selected-set membership and exact CReM
operation/site/environment compatibility using the pinned CReM implementation.

On first access to a run after server startup, the service also compares the
installed deterministic package hash with `run_metadata.tool_source_sha256`.
A run initialized with different service code is rejected rather than silently
resumed. Filesystem ownership remains the enforcement mechanism; this hash check
is an additional drift detector.

## Custom analysis and artifacts

The agent may create any script or artifact in its own workspace. To retain a
small artifact, call `import_artifact` with `logical_name`, uppercase
`artifact_type`, optional metadata/hash, and at most 16 MiB of base64 bytes.
The server decodes, hashes, and writes a new service-owned regular file using a
generated identifier; it never opens an agent-selected path.

Then call `record_custom_analysis` with structured `parameters`, `result`, and
`provenance`, plus optional `mol_id`, `iteration`, and imported `artifact_ids`.
The service bounds and validates JSON and references. These records are marked
`AGENT_GENERATED`; they never alter docking score/status, budget, properties,
genealogy, or canonical deterministic results.

`export_readonly_snapshot` accepts no destination path. It uses SQLite backup
to create a mode-`0440` disposable file under the configured exports directory.
The agent may copy and modify that file in its workspace. It is never imported
or used as authoritative state.

`record_service_environment_snapshot` inventories the isolated deterministic
service environment. The older `record_environment_snapshot` name remains a
compatibility alias with exactly that meaning; it does not observe packages
installed by the agent in its analysis environment. The search agent records those
packages explicitly with `record_analysis_environment`, or includes them in
`record_custom_analysis` provenance. Submitted analysis-environment inventories
are evidence, not canonical service-state measurements.

## Restart and validation

Scientific state lives only in service-owned run storage, not the server
process. Restarting the server reloads the run through `AgentService.resume`;
existing `SUCCESS`/`FAILED` rows and snapshots remain intact and `PENDING` work
remains resumable.

Ordinary unit tests cover run-ID/path rejection, the allowlist, custom analysis,
artifact copying, snapshot isolation, and server restart. The privileged
`tests/integration/test_os_boundary.py` suite requires root and these variables:

Use a disposable validation run, not scientific production data: a deliberately
misconfigured boundary can let a negative test mutate its target before failing.

```bash
CREM_AGENT_OS_TEST_DB=/var/lib/crem-agent/runs/abc123/run.sqlite
CREM_AGENT_OS_TEST_SOURCE=/opt/crem-agent-service/lib/python/site-packages/crem_agent/service.py
CREM_AGENT_OS_TEST_ENV_FILE=/opt/crem-agent-service/pyvenv.cfg
CREM_AGENT_OS_TEST_SERVICE_CONFIG=/etc/systemd/system/crem-agent-server.service
CREM_AGENT_OS_TEST_SEARCH_USER=search-agent
CREM_AGENT_OS_TEST_CLIENT=/opt/crem-agent-analysis/bin/crem-agent
CREM_AGENT_OS_TEST_SOCKET=/run/crem-agent/agent.sock
CREM_AGENT_OS_TEST_RUN_ID=abc123
```

It first requires every attack utility, then attempts direct SQLite mutation,
truncation, replacement, rename, and source/environment/config modification from
the search identity. Each negative attempt must fail and leave authoritative
hashes, relevant inodes, and molecule/action row counts unchanged. The suite also
fails if the search identity has non-interactive sudo, service-manager control, or
access to a privileged Docker/Podman socket. Run it against a quiescent disposable
run so legitimate concurrent service writes cannot invalidate the before/after
checks.
