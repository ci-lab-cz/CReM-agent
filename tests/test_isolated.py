import errno
import io
import json
import os
import signal
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from crem_agent.cli import _parse_scientific_inputs, main as cli_main
from crem_agent.cli_support import CLIError
from crem_agent.config import RunConfig
from crem_agent.errors import ConfigurationError, LocalProviderError, StateError
from crem_agent.isolated import (
    IsolatedRunConfig,
    _remove_private_directory,
    ProviderRuntime,
    _claim_sandbox,
    _preflight_resumed_provider,
    _SubscriptionPreflightError,
    _PathAliases,
    _create_service_socket_directory,
    _remove_private_directory,
    _report_active_site,
    _report_provider_usage,
    _report_diversity_feasibility,
    _report_service_progress,
    _record_provider_home,
    _run_child,
    _terminate_process_group,
    _wait_for_service,
    _validate_claude_cli_capabilities,
    discover_provider_runtime,
    preflight_isolated_provider,
    _verify_analysis_inputs,
    _verify_active_site_policy,
    _verify_isolation_manifest,
    _verify_provider_home,
    _verify_requested_protein_h,
    build_bwrap_command,
    preflight_bwrap,
    prepare_provider_home,
    refresh_snapshot,
    run_isolated,
)
from crem_agent.local_provider import LocalProviderConfig
from crem_agent.server import AgentRPCServer
from crem_agent.service import AgentService
from conftest import add_seed


def _isolated_config(tmp_path, *, agent="codex"):
    crem = tmp_path / "v2.db"
    crem.touch()
    local = LocalProviderConfig(
        base_url="http://127.0.0.1:8080/v1", model="test-model",
    ).provenance() if agent == "local" else {}
    return IsolatedRunConfig(
        run_id="target-r0",
        workspace_root=tmp_path / "scratch",
        state_root=tmp_path / "persistent" / "service-runs",
        run_config=RunConfig(
            output_db=tmp_path / "ignored.sqlite",
            crem_db=crem,
            agent_provider=agent,
            agent_model="test-model",
            agent_provider_config=local,
        ),
        agent=agent,
        model="test-model",
        rollover_context_tokens=(24_576 if agent == "local" else 64_000),
        local_base_url=("http://127.0.0.1:8080/v1" if agent == "local" else None),
    )


def _mount_pairs(command):
    pairs = []
    for index, value in enumerate(command[:-2]):
        if value in {"--bind", "--ro-bind"}:
            pairs.append((value, command[index + 1], command[index + 2]))
    return pairs


@pytest.mark.parametrize("agent", ["local", "claude", "codex"])
def test_isolated_rollover_defaults_are_disabled(tmp_path, agent):
    config = replace(_isolated_config(tmp_path, agent=agent), rollover_context_tokens=None)
    assert config.rollover_context_tokens == 0
    assert config.rollover_provider_requests == 0
    assert config.run_config.session_rollover_every == 0
    explicit = replace(config, rollover_context_tokens=16_384, rollover_provider_requests=10)
    assert explicit.rollover_context_tokens == 16_384
    assert explicit.rollover_provider_requests == 10


def test_private_directory_removal_retries_transient_nfs_error(tmp_path, monkeypatch):
    directory = tmp_path / "private"
    directory.mkdir()
    attempts = 0
    real_rmtree = shutil.rmtree
    delays = []

    def flaky_rmtree(path):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise OSError(errno.ENOTEMPTY, "Directory not empty", path)
        real_rmtree(path)

    monkeypatch.setattr("crem_agent.isolated.shutil.rmtree", flaky_rmtree)
    monkeypatch.setattr("crem_agent.isolated.time.sleep", delays.append)

    _remove_private_directory(directory)

    assert attempts == 3
    assert delays == [0.05, 0.1]
    assert not directory.exists()


def test_private_directory_removal_retries_missing_child_race(tmp_path, monkeypatch):
    directory = tmp_path / "private"
    directory.mkdir()
    (directory / "remaining").touch()
    attempts = 0
    real_rmtree = shutil.rmtree
    delays = []

    def flaky_rmtree(path):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise FileNotFoundError(errno.ENOENT, "No such file", path / "vanished")
        real_rmtree(path)

    monkeypatch.setattr("crem_agent.isolated.shutil.rmtree", flaky_rmtree)
    monkeypatch.setattr("crem_agent.isolated.time.sleep", delays.append)

    _remove_private_directory(directory)

    assert attempts == 2
    assert delays == [0.05]
    assert not directory.exists()


def test_private_directory_removal_does_not_retry_other_errors(tmp_path, monkeypatch):
    directory = tmp_path / "private"
    directory.mkdir()
    attempts = 0

    def denied_rmtree(path):
        nonlocal attempts
        attempts += 1
        raise PermissionError(errno.EACCES, "Permission denied", path)

    monkeypatch.setattr("crem_agent.isolated.shutil.rmtree", denied_rmtree)

    with pytest.raises(PermissionError):
        _remove_private_directory(directory)

    assert attempts == 1


def test_bwrap_command_mounts_only_explicit_resources(tmp_path):
    config = _isolated_config(tmp_path)
    sandbox = tmp_path / "scratch" / "crem-agent-target-r0"
    for name in ("work", "tmp", "analysis-env", "tool-bin"):
        (sandbox / name).mkdir(parents=True, exist_ok=True)
    snapshot = sandbox / "state" / "run.sqlite3"
    snapshot.parent.mkdir()
    snapshot.touch()
    inputs = tmp_path / "persistent" / "service-runs" / "target-r0" / "inputs"
    inputs.mkdir(parents=True)
    (inputs / "analysis").mkdir()
    (inputs / "analysis" / "protein_h.pdb").write_text("ATOM")
    (inputs / "analysis" / "active_site.pdb").write_text("ATOM")
    socket_dir = sandbox / "service-host"
    socket_dir.mkdir()
    provider_home = sandbox / "provider-home" / "codex"
    provider_home.mkdir(parents=True)
    provider = tmp_path / "codex"
    provider.write_bytes(b"\x7fELFbinary")
    provider_runtime = discover_provider_runtime("codex", provider)
    bwrap = Path("/usr/bin/bwrap")

    command = build_bwrap_command(
        config, sandbox, socket_dir / "agent.sock", snapshot, inputs,
        provider_home, provider_runtime, bwrap,
    )
    mounts = _mount_pairs(command)
    assert ("--bind", str(sandbox / "work"), "/workspace/work") in mounts
    assert ("--ro-bind", str(snapshot), "/workspace/run.sqlite3") in mounts
    assert ("--ro-bind", str(config.run_config.crem_db.resolve()), "/workspace/crem-db/v2.db") in mounts
    assert ("--ro-bind", str(inputs), "/workspace/inputs") in mounts
    assert ("--ro-bind", str(socket_dir), "/workspace/service") in mounts
    assert ("--bind", str(provider_home), "/workspace/home") in mounts
    assert not any(source == str(Path.home()) for _kind, source, _target in mounts)
    assert not any(source == str(tmp_path) for _kind, source, _target in mounts)
    assert "--unshare-user" in command and "--cap-drop" in command
    assert "CREM_AGENT_FILESYSTEM_ISOLATED" in command
    assert "CREM_AGENT_PROTEIN_H_PATH" in command
    assert "CREM_AGENT_ACTIVE_SITE_PATH" in command
    assert "CREM_AGENT_MANAGEMENT_TOKEN" not in command
    assert command[command.index("--") + 1:command.index("--") + 3] == [
        "/workspace/tool/bin/crem-agent", "run",
    ]
    assert command[command.index("--max-output-length-recoveries-per-iteration") + 1] == "2"
    sandbox_path = command[command.index("PATH") + 1].split(":")
    assert sandbox_path.index("/usr/bin") < sandbox_path.index("/workspace/analysis-env/bin")


def test_safe_python_launch_ignores_writable_work_module(tmp_path):
    work = tmp_path / "work"
    trusted = tmp_path / "trusted"
    work.mkdir()
    trusted.mkdir()
    (work / "sqlite3.py").write_text("raise RuntimeError('workspace import shadow')\n")
    (trusted / "runner.py").write_text("import sqlite3; print(sqlite3.__file__)\n")
    completed = subprocess.run(
        [sys.executable, str(trusted / "runner.py")],
        cwd=work, capture_output=True, text=True, check=True,
    )
    assert str(work / "sqlite3.py") not in completed.stdout


def test_local_bwrap_uses_same_policy_without_provider_or_auth_mount(tmp_path):
    config = _isolated_config(tmp_path, agent="local")
    sandbox = tmp_path / "scratch" / "crem-agent-target-r0"
    for name in ("work", "tmp", "analysis-env", "tool-bin", "runtime"):
        (sandbox / name).mkdir(parents=True, exist_ok=True)
    (sandbox / "runtime" / "passwd").write_text("agent:x:1:1::/workspace/home:/bin/sh\n")
    (sandbox / "runtime" / "group").write_text("agent:x:1:\n")
    snapshot = sandbox / "state" / "run.sqlite3"
    snapshot.parent.mkdir()
    snapshot.touch()
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    socket_dir = tmp_path / "socket"
    socket_dir.mkdir()
    provider_home = sandbox / "provider-home" / "local"
    provider_home.mkdir(parents=True)

    command = build_bwrap_command(
        config, sandbox, socket_dir / "agent.sock", snapshot, inputs,
        provider_home, None, Path("/usr/bin/bwrap"),
    )
    mounts = _mount_pairs(command)
    assert not any(target.startswith("/workspace/tool/provider-runtime/node_modules")
                   for _kind, _source, target in mounts)
    assert not any(".claude" in source or ".codex" in source
                   for _kind, source, _target in mounts)
    assert "--local-base-url" in command
    assert "CREM_AGENT_LOCAL_API_KEY" not in command


def test_subscription_provider_rejects_local_credential_options(tmp_path):
    key_file = tmp_path / "local.key"
    key_file.write_text("secret", encoding="utf-8")
    config = replace(_isolated_config(tmp_path), local_api_key_file=key_file)

    with pytest.raises(ConfigurationError, match="require --agent local"):
        config.validate()


def test_local_preflight_and_launch_share_mount_builder(tmp_path, monkeypatch):
    base = _isolated_config(tmp_path, agent="local")
    provider_config = LocalProviderConfig(
        base_url=base.local_base_url or "", model=base.model,
        backend="vllm", reasoning_effort="high",
    ).provenance()
    config = replace(
        base,
        effort="high", local_backend="vllm",
        run_config=replace(base.run_config, agent_provider_config=provider_config),
    )
    sandbox = tmp_path / "sandbox"
    for name in ("work", "tmp", "analysis-env", "tool-bin", "runtime"):
        (sandbox / name).mkdir(parents=True, exist_ok=True)
    (sandbox / "runtime" / "passwd").write_text("x")
    (sandbox / "runtime" / "group").write_text("x")
    provider_home = sandbox / "provider-home"
    provider_home.mkdir()
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    socket_dir = tmp_path / "socket"
    socket_dir.mkdir()
    snapshot = tmp_path / "run.sqlite3"
    snapshot.touch()
    commands = []
    connections = []

    class TrackingConnection(sqlite3.Connection):
        was_closed = False

        def close(self):
            self.was_closed = True
            super().close()

    real_connect = sqlite3.connect

    def tracking_connect(*args, **kwargs):
        connection = real_connect(*args, factory=TrackingConnection, **kwargs)
        connections.append(connection)
        return connection

    def fake_run(command, purpose, **kwargs):
        commands.append((purpose, command, kwargs))
        output = json.dumps({
            "ok": True,
            "result": {"reported_model": "test-model", "models_object": "list"},
        })
        return SimpleNamespace(returncode=0, stdout=output)

    monkeypatch.setattr("crem_agent.isolated._run_sandbox_preflight_command", fake_run)
    monkeypatch.setattr("crem_agent.isolated.sqlite3.connect", tracking_connect)
    preflight_isolated_provider(
        config, sandbox, provider_home, None, Path("/usr/bin/bwrap")
    )
    assert connections[0].was_closed is True
    production = build_bwrap_command(
        config, sandbox, socket_dir / "agent.sock", snapshot, inputs,
        provider_home, None, Path("/usr/bin/bwrap"),
    )
    assert len(commands) == 2
    production_targets = [
        (kind, target) for kind, _source, target in _mount_pairs(production)
    ]
    for _purpose, command, _kwargs in commands:
        assert [
            (kind, target) for kind, _source, target in _mount_pairs(command)
        ] == production_targets
    local_preflight = next(item for item in commands if item[0] == "local-provider")
    assert local_preflight[2]["timeout"] == config.local_timeout_seconds * 102 + 30
    assert command[-2:] != [] and "/workspace/work" in command


def test_local_preflight_preserves_structured_provider_failure(tmp_path, monkeypatch):
    config = _isolated_config(tmp_path, agent="local")
    sandbox = tmp_path / "sandbox"
    for name in ("work", "tmp", "analysis-env", "tool-bin", "runtime"):
        (sandbox / name).mkdir(parents=True, exist_ok=True)
    (sandbox / "runtime" / "passwd").write_text("x")
    (sandbox / "runtime" / "group").write_text("x")
    provider_home = sandbox / "provider-home"
    provider_home.mkdir()

    calls = 0

    def fake_run(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return SimpleNamespace(returncode=0, stdout="")
        return SimpleNamespace(returncode=2, stdout=json.dumps({
            "ok": False, "error": "LocalProviderError",
            "message": "local inference server request failed",
            "details": {"category": "UNAVAILABLE", "retryable": True},
        }))

    monkeypatch.setattr("crem_agent.isolated._run_sandbox_preflight_command", fake_run)
    with pytest.raises(LocalProviderError) as captured:
        preflight_isolated_provider(
            config, sandbox, provider_home, None, Path("/usr/bin/bwrap")
        )
    assert captured.value.details == {"category": "UNAVAILABLE", "retryable": True}


def test_service_socket_runtime_path_is_private_short_and_workspace_independent(tmp_path):
    long_workspace = tmp_path / ("very-long-workspace-component-" * 5)
    long_workspace.mkdir()

    directory = _create_service_socket_directory()
    try:
        socket_path = directory / "agent.sock"
        assert directory.parent == Path("/tmp")
        assert len(os.fsencode(socket_path)) < 108
        assert directory.stat().st_mode & 0o777 == 0o700
        assert not socket_path.is_relative_to(long_workspace)
    finally:
        directory.rmdir()


def test_isolated_client_bootstraps_mounted_source_without_environment(tmp_path):
    from crem_agent.isolated import _write_client

    tool_bin = tmp_path / "tool-bin"
    _write_client(tool_bin)

    content = (tool_bin / "crem-agent").read_text(encoding="utf-8")
    assert "sys.path.insert(0, '/workspace/tool/python')" in content
    assert content.index("sys.path.insert") < content.index("from crem_agent.cli import main")


def test_snapshot_backup_includes_committed_wal_state(tmp_path):
    authoritative = tmp_path / "authoritative.sqlite"
    connection = sqlite3.connect(authoritative)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("CREATE TABLE values_table(value TEXT)")
    connection.execute("INSERT INTO values_table VALUES ('current')")
    connection.commit()

    snapshot = tmp_path / "snapshot.sqlite"
    refresh_snapshot(authoritative, snapshot)
    with sqlite3.connect(f"file:{snapshot}?mode=ro", uri=True) as copied:
        assert copied.execute("SELECT value FROM values_table").fetchone()[0] == "current"
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            copied.execute("INSERT INTO values_table VALUES ('forbidden')")
    connection.close()


def test_archived_analysis_inputs_are_hash_verified(tmp_path):
    from crem_agent.util import file_sha256

    run = tmp_path / "run"
    archived = run / "inputs" / "analysis" / "reference" / "ligand.sdf"
    archived.parent.mkdir(parents=True)
    archived.write_text("molecule")
    metadata = run / "metadata"
    metadata.mkdir()
    (metadata / "boundary.json").write_text(json.dumps({
        "analysis_inputs": [{
            "logical_name": "reference/ligand.sdf",
            "sha256": file_sha256(archived),
        }],
    }))
    _verify_analysis_inputs(run)
    archived.write_text("changed")
    with pytest.raises(ConfigurationError, match="differs from initialization"):
        _verify_analysis_inputs(run)


def test_resumed_protein_h_must_match_immutable_archived_input(tmp_path):
    from crem_agent.util import file_sha256

    run = tmp_path / "run"
    metadata = run / "metadata"
    metadata.mkdir(parents=True)
    protein_h = tmp_path / "protein_h.pdb"
    protein_h.write_text("ATOM hydrogenated")
    (metadata / "boundary.json").write_text(json.dumps({
        "analysis_inputs": [{
            "logical_name": "protein_h.pdb",
            "sha256": file_sha256(protein_h),
        }],
    }))

    _verify_requested_protein_h(run, {"protein_h.pdb": protein_h})
    protein_h.write_text("different")
    with pytest.raises(ConfigurationError, match="differs from the immutable input"):
        _verify_requested_protein_h(run, {"protein_h.pdb": protein_h})
    (metadata / "boundary.json").write_text(json.dumps({"analysis_inputs": []}))
    with pytest.raises(ConfigurationError, match="cannot be added"):
        _verify_requested_protein_h(run, {"protein_h.pdb": protein_h})


def test_resumed_active_site_margin_is_immutable(tmp_path):
    metadata = tmp_path / "metadata"
    metadata.mkdir()
    (metadata / "boundary.json").write_text(json.dumps({
        "active_site": {"status": "CREATED", "margin_angstrom": 5.0},
    }))

    assert _verify_active_site_policy(tmp_path, 5.0)["status"] == "CREATED"
    with pytest.raises(ConfigurationError, match="margin differs"):
        _verify_active_site_policy(tmp_path, 0.0)


def test_isolated_manifest_requires_matching_bwrap_provenance(tmp_path):
    metadata = tmp_path / "metadata"
    metadata.mkdir()
    expected = {
        "boundary": "filesystem-namespace", "bwrap_path": "/usr/bin/bwrap",
        "bwrap_sha256": "a" * 64, "bwrap_version": "bubblewrap 1.0",
        "mount_policy_version": 2,
    }
    (metadata / "boundary.json").write_text(json.dumps({
        "isolation_mode": "same-user-bubblewrap", "isolation_metadata": expected,
    }))
    _verify_isolation_manifest(tmp_path, expected)
    with pytest.raises(ConfigurationError, match="differs for bwrap_sha256"):
        _verify_isolation_manifest(tmp_path, {**expected, "bwrap_sha256": "b" * 64})


def test_provider_home_copies_only_selected_provider_state(tmp_path, monkeypatch):
    host_home = tmp_path / "host-home"
    (host_home / ".codex").mkdir(parents=True)
    (host_home / ".codex" / "auth.json").write_text('{"token":"secret"}')
    (host_home / ".claude").mkdir()
    (host_home / ".claude" / ".credentials.json").write_text('{"token":"other"}')
    (host_home / ".claude.json").write_text('{"projects":{"other-run":"history"}}')
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: host_home))

    destination = tmp_path / "sandbox-home"
    prepare_provider_home("codex", destination)

    assert (destination / ".codex" / "auth.json").is_file()
    assert not (destination / ".claude").exists()
    assert not (destination / ".codex" / "config.toml").exists()
    assert not (destination / ".codex" / "sessions").exists()
    claude_home = tmp_path / "claude-home"
    prepare_provider_home("claude", claude_home)
    assert (claude_home / ".claude" / ".credentials.json").is_file()
    assert not (claude_home / ".claude.json").exists()
    assert not (claude_home / ".codex").exists()


@pytest.mark.parametrize("agent, credential", [
    ("codex", ".codex/auth.json"),
    ("claude", ".claude/.credentials.json"),
])
def test_persistent_home_uses_refreshed_preflight_credential_only(
        tmp_path, monkeypatch, agent, credential):
    host_home = tmp_path / "host-home"
    host_credential = host_home / credential
    host_credential.parent.mkdir(parents=True)
    host_credential.write_text('{"token":"old"}')
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: host_home))

    preflight_home = tmp_path / "preflight-home"
    prepare_provider_home(agent, preflight_home)

    def successful_preflight():
        (preflight_home / credential).write_text('{"token":"refreshed"}')
        (preflight_home / "history.jsonl").write_text("prior context")
        (preflight_home / ".cache").mkdir()
        (preflight_home / ".cache" / "state").write_text("provider cache")

    successful_preflight()
    persistent_home = tmp_path / "persistent-home"
    prepare_provider_home(agent, persistent_home,
                          credential_source_home=preflight_home)

    assert (persistent_home / credential).read_text() == '{"token":"refreshed"}'
    assert host_credential.read_text() == '{"token":"old"}'
    assert not (persistent_home / "history.jsonl").exists()
    assert not (persistent_home / ".cache").exists()
    assert sorted(path.name for path in persistent_home.iterdir()) == [
        ".codex" if agent == "codex" else ".claude"
    ]


@pytest.mark.parametrize("agent,credential", [
    ("claude", ".claude/.credentials.json"),
    ("codex", ".codex/auth.json"),
])
def test_resume_recovers_only_from_validated_host_credential(
        tmp_path, monkeypatch, agent, credential):
    config = _isolated_config(tmp_path, agent=agent)
    host_home = tmp_path / "host-home"
    source = host_home / credential
    source.parent.mkdir(parents=True)
    source.write_text('{"token":"host-new"}')
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: host_home))
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    provider_home = tmp_path / "run" / "provider-home"
    provider_home.parent.mkdir()
    prepare_provider_home(agent, provider_home)
    private_credential = provider_home / credential
    private_credential.write_text('{"token":"private-old"}')
    private_history = provider_home / "history.jsonl"
    private_history.write_text("run-private history")
    observed = []

    def fake_preflight(_config, _sandbox, candidate, *_args):
        value = (candidate / credential).read_text()
        observed.append(value)
        if "private-old" in value:
            raise _SubscriptionPreflightError("expired")
        (candidate / credential).write_text('{"token":"host-refreshed"}')
        (candidate / "unrelated-cache").write_text("not persistent")
        return {"provider_cli_version": "test"}

    monkeypatch.setattr("crem_agent.isolated.preflight_isolated_provider", fake_preflight)
    result = _preflight_resumed_provider(config, sandbox, provider_home, None, Path("/usr/bin/bwrap"))
    assert result == {"provider_cli_version": "test"}
    assert observed == ['{"token":"private-old"}', '{"token":"host-new"}']
    assert private_credential.read_text() == '{"token":"host-refreshed"}'
    assert private_credential.stat().st_mode & 0o777 == 0o600
    assert source.read_text() == '{"token":"host-new"}'
    assert private_history.read_text() == "run-private history"
    assert not (provider_home / "unrelated-cache").exists()
    assert not list(sandbox.glob(".credential-recovery-*"))


def test_failed_resume_credential_recovery_keeps_private_home(tmp_path, monkeypatch):
    config = _isolated_config(tmp_path, agent="claude")
    host_home = tmp_path / "host-home"
    source = host_home / ".claude" / ".credentials.json"
    source.parent.mkdir(parents=True)
    source.write_text('{"token":"host-old"}')
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: host_home))
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    provider_home = tmp_path / "run" / "provider-home"
    provider_home.parent.mkdir()
    prepare_provider_home("claude", provider_home)
    private_credential = provider_home / ".claude" / ".credentials.json"
    private_credential.write_text('{"token":"private-old"}')
    monkeypatch.setattr(
        "crem_agent.isolated.preflight_isolated_provider",
        lambda *_args: (_ for _ in ()).throw(_SubscriptionPreflightError("expired")),
    )
    with pytest.raises(ConfigurationError, match="neither the run-private nor the host"):
        _preflight_resumed_provider(config, sandbox, provider_home, None, Path("/usr/bin/bwrap"))
    assert private_credential.read_text() == '{"token":"private-old"}'
    assert not list(sandbox.glob(".credential-recovery-*"))


def test_resume_prefers_valid_run_private_credential(tmp_path, monkeypatch):
    config = _isolated_config(tmp_path, agent="claude")
    host_home = tmp_path / "host-home"
    source = host_home / ".claude" / ".credentials.json"
    source.parent.mkdir(parents=True)
    source.write_text('{"token":"host-stale"}')
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: host_home))
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    provider_home = tmp_path / "run" / "provider-home"
    provider_home.parent.mkdir()
    prepare_provider_home("claude", provider_home)
    private_credential = provider_home / ".claude" / ".credentials.json"
    private_credential.write_text('{"token":"private-current"}')

    def fake_preflight(_config, _sandbox, candidate, *_args):
        assert (candidate / ".claude" / ".credentials.json").read_text() == (
            '{"token":"private-current"}'
        )
        (candidate / ".claude" / ".credentials.json").write_text(
            '{"token":"private-refreshed"}'
        )
        return {"provider_cli_version": "test"}

    monkeypatch.setattr("crem_agent.isolated.preflight_isolated_provider", fake_preflight)
    _preflight_resumed_provider(config, sandbox, provider_home, None, Path("/usr/bin/bwrap"))
    assert private_credential.read_text() == '{"token":"private-refreshed"}'
    assert source.read_text() == '{"token":"host-stale"}'


def test_resume_does_not_fallback_for_non_auth_preflight_error(tmp_path, monkeypatch):
    config = _isolated_config(tmp_path, agent="claude")
    host_home = tmp_path / "host-home"
    source = host_home / ".claude" / ".credentials.json"
    source.parent.mkdir(parents=True)
    source.write_text('{"token":"host-new"}')
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: host_home))
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    provider_home = tmp_path / "run" / "provider-home"
    provider_home.parent.mkdir()
    prepare_provider_home("claude", provider_home)
    private_credential = provider_home / ".claude" / ".credentials.json"
    private_credential.write_text('{"token":"private-old"}')
    calls = []

    def fail_preflight(_config, _sandbox, candidate, *_args):
        calls.append(candidate)
        raise ConfigurationError("provider runtime failure")

    monkeypatch.setattr("crem_agent.isolated.preflight_isolated_provider", fail_preflight)
    with pytest.raises(ConfigurationError, match="provider runtime failure"):
        _preflight_resumed_provider(config, sandbox, provider_home, None, Path("/usr/bin/bwrap"))
    assert len(calls) == 1
    assert private_credential.read_text() == '{"token":"private-old"}'


def test_provider_home_refuses_existing_state_instead_of_reusing_it(tmp_path, monkeypatch):
    host_home = tmp_path / "host-home"
    (host_home / ".codex").mkdir(parents=True)
    (host_home / ".codex" / "auth.json").write_text('{"token":"secret"}')
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: host_home))
    destination = tmp_path / "provider-home" / "codex"
    destination.parent.mkdir()
    destination.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (destination / ".codex").symlink_to(outside, target_is_directory=True)

    with pytest.raises(ConfigurationError, match="fresh provider home"):
        prepare_provider_home("codex", destination)
    assert not (outside / "auth.json").exists()
    assert (destination / ".codex").is_symlink()


def test_provider_home_is_owned_by_one_persistent_run(tmp_path):
    config_a = _isolated_config(tmp_path, agent="local")
    config_b = replace(config_a, run_id="target-r1")
    root = tmp_path / "persistent" / "service-runs"
    homes = []
    for config in (config_a, config_b):
        run_dir = root / config.run_id
        (run_dir / "metadata").mkdir(parents=True)
        home = run_dir / "provider-home"
        home.mkdir(mode=0o700)
        _record_provider_home(run_dir, config, home, {})
        assert _verify_provider_home(run_dir, config) == home
        homes.append(home)
    assert homes[0] != homes[1]
    with pytest.raises(ConfigurationError, match="ownership"):
        _verify_provider_home(root / config_a.run_id, config_b)
    with pytest.raises(ConfigurationError, match="fresh provider home"):
        prepare_provider_home("codex", homes[0])


def test_disposable_workspace_rejects_another_state_root(tmp_path):
    sandbox = tmp_path / "scratch" / "crem-agent-target-r0"
    sandbox.parent.mkdir()
    first = tmp_path / "state-a"
    _claim_sandbox(sandbox, "target-r0", first)
    _claim_sandbox(sandbox, "target-r0", first)
    with pytest.raises(ConfigurationError, match="another run"):
        _claim_sandbox(sandbox, "target-r0", tmp_path / "state-b")
    with pytest.raises(ConfigurationError, match="another run"):
        _claim_sandbox(sandbox, "target-r1", first)
    linked = tmp_path / "linked-sandbox"
    linked.symlink_to(sandbox, target_is_directory=True)
    with pytest.raises(ConfigurationError, match="real directories"):
        _claim_sandbox(linked, "target-r0", first)


def test_provider_home_rejects_linked_ownership_metadata(tmp_path):
    config = _isolated_config(tmp_path, agent="local")
    run_dir = tmp_path / "persistent" / config.run_id
    metadata = run_dir / "metadata"
    metadata.mkdir(parents=True)
    home = run_dir / "provider-home"
    home.mkdir(mode=0o700)
    _record_provider_home(run_dir, config, home, {})
    record = metadata / "provider-home.json"
    copy = metadata / "record-copy.json"
    record.rename(copy)
    record.symlink_to(copy)
    with pytest.raises(ConfigurationError, match="may not be a symlink"):
        _verify_provider_home(run_dir, config)


def test_bwrap_preflight_reports_disabled_user_namespaces(monkeypatch):
    monkeypatch.setattr(
        "crem_agent.isolated.subprocess.run",
        lambda *_args, **_kwargs: SimpleNamespace(returncode=1, stdout="", stderr="namespace denied"),
    )
    with pytest.raises(ConfigurationError, match="user namespaces.*namespace denied"):
        preflight_bwrap(Path("/usr/bin/bwrap"))


def test_provider_runtime_discovery_preserves_recognized_package_layout(tmp_path):
    package = tmp_path / "node_modules" / "@openai" / "codex"
    platform = tmp_path / "node_modules" / "@openai" / "codex-linux-x64"
    executable = package / "bin" / "codex.js"
    executable.parent.mkdir(parents=True)
    platform.mkdir(parents=True)
    executable.write_text("#!/usr/bin/env node\n")
    (package / "package.json").write_text(json.dumps({
        "name": "@openai/codex",
        "optionalDependencies": {"@openai/codex-linux-x64": "1.0.0"},
    }))
    (platform / "package.json").write_text(json.dumps({"name": "@openai/codex-linux-x64"}))

    runtime = discover_provider_runtime("codex", executable)

    assert runtime.mount_source == package
    assert runtime.mount_target == "/workspace/tool/provider-runtime/node_modules/@openai/codex"
    assert runtime.sandbox_executable.endswith("/bin/codex.js")
    assert runtime.kind == "node-package"
    assert runtime.additional_mounts == ((
        platform.resolve(),
        "/workspace/tool/provider-runtime/node_modules/@openai/codex-linux-x64",
    ),)


def test_provider_runtime_rejects_dependency_symlink_outside_installation(tmp_path):
    package = tmp_path / "node_modules" / "@openai" / "codex"
    executable = package / "bin" / "codex.js"
    executable.parent.mkdir(parents=True)
    executable.write_text("#!/usr/bin/env node\n")
    (package / "package.json").write_text(json.dumps({
        "name": "@openai/codex", "dependencies": {"untrusted": "1.0.0"},
    }))
    outside = tmp_path / "private-project"
    outside.mkdir()
    (outside / "package.json").write_text(json.dumps({"name": "untrusted"}))
    (tmp_path / "node_modules" / "untrusted").symlink_to(outside, target_is_directory=True)

    with pytest.raises(ConfigurationError, match="outside its installation root"):
        discover_provider_runtime("codex", executable)


def test_provider_runtime_discovery_rejects_unknown_wrapper(tmp_path):
    executable = tmp_path / "codex"
    executable.write_text("#!/bin/sh\nexit 0\n")
    with pytest.raises(ConfigurationError, match="unrecognized script/wrapper"):
        discover_provider_runtime("codex", executable)


def test_provider_preflight_uses_production_mount_builder(tmp_path, monkeypatch):
    config = _isolated_config(tmp_path)
    sandbox = tmp_path / "scratch" / "crem-agent-target-r0"
    for name in ("work", "tmp", "analysis-env", "tool-bin", "runtime"):
        (sandbox / name).mkdir(parents=True, exist_ok=True)
    provider_home = sandbox / "provider-home" / "codex"
    provider_home.mkdir(parents=True)
    runtime = ProviderRuntime(
        tmp_path / "codex", "/workspace/tool/provider/codex",
        "/workspace/tool/provider/codex", "native-executable",
    )
    calls = []
    connections = []
    real_connect = sqlite3.connect

    class TrackingConnection(sqlite3.Connection):
        was_closed = False

        def close(self):
            self.was_closed = True
            super().close()

    def tracking_connect(*args, **kwargs):
        connection = real_connect(*args, factory=TrackingConnection, **kwargs)
        connections.append(connection)
        return connection

    def fake_builder(*args, child=None, **kwargs):
        calls.append((args, child, kwargs))
        return child or ["production"]

    def fake_run(command, **_kwargs):
        output = "Logged in using ChatGPT" if "status" in command else ""
        return SimpleNamespace(returncode=0, stdout=output)

    monkeypatch.setattr("crem_agent.isolated.sqlite3.connect", tracking_connect)
    monkeypatch.setattr("crem_agent.isolated.build_bwrap_command", fake_builder)
    monkeypatch.setattr("crem_agent.isolated.subprocess.run", fake_run)
    preflight_isolated_provider(
        config, sandbox, provider_home, runtime, Path("/usr/bin/bwrap")
    )

    assert connections[0].was_closed
    assert len(calls) == 3
    assert all(call[0][0] is config for call in calls)
    assert all(call[0][6] is runtime for call in calls)


def test_claude_preflight_checks_required_cli_options(tmp_path, monkeypatch):
    config = _isolated_config(tmp_path, agent="claude")
    sandbox = tmp_path / "scratch" / "crem-agent-target-r0"
    for name in ("work", "tmp", "analysis-env", "tool-bin", "runtime"):
        (sandbox / name).mkdir(parents=True, exist_ok=True)
    provider_home = sandbox / "provider-home" / "claude"
    provider_home.mkdir(parents=True)
    runtime = ProviderRuntime(
        tmp_path / "claude", "/workspace/tool/provider/claude",
        "/workspace/tool/provider/claude", "native-executable",
    )

    monkeypatch.setattr(
        "crem_agent.isolated.build_bwrap_command",
        lambda *_args, child=None, **_kwargs: child or ["production"],
    )

    def fake_run(command, **_kwargs):
        if "--help" in command:
            output = "--tools <tools>\n--disable-slash-commands\n"
        elif "status" in command:
            output = json.dumps({
                "loggedIn": True, "authMethod": "claude.ai",
                "apiProvider": "firstParty", "subscriptionType": "pro",
            })
        elif "--print" in command:
            output = json.dumps({"type": "result", "is_error": False, "result": "OK"})
        else:
            output = ""
        return SimpleNamespace(returncode=0, stdout=output)

    monkeypatch.setattr("crem_agent.isolated.subprocess.run", fake_run)
    preflight_isolated_provider(
        config, sandbox, provider_home, runtime, Path("/usr/bin/bwrap")
    )


def test_provider_authentication_failure_is_distinct_from_runtime_failure(tmp_path, monkeypatch):
    config = _isolated_config(tmp_path, agent="claude")
    sandbox = tmp_path / "scratch" / "crem-agent-target-r0"
    for name in ("work", "tmp", "analysis-env", "tool-bin", "runtime"):
        (sandbox / name).mkdir(parents=True, exist_ok=True)
    provider_home = sandbox / "provider-home" / "claude"
    provider_home.mkdir(parents=True)
    runtime = ProviderRuntime(
        tmp_path / "claude", "/workspace/tool/provider/claude",
        "/workspace/tool/provider/claude", "native-executable",
    )
    monkeypatch.setattr(
        "crem_agent.isolated.build_bwrap_command",
        lambda *_args, child=None, **_kwargs: child or ["production"],
    )

    def fake_run(command, **_kwargs):
        if "--help" in command:
            return SimpleNamespace(returncode=0, stdout="--disable-slash-commands\n--tools")
        if "status" in command:
            return SimpleNamespace(returncode=1, stdout="expired")
        return SimpleNamespace(returncode=0, stdout="test version")

    monkeypatch.setattr("crem_agent.isolated.subprocess.run", fake_run)
    with pytest.raises(_SubscriptionPreflightError, match="subscription authentication"):
        preflight_isolated_provider(config, sandbox, provider_home, runtime, Path("/usr/bin/bwrap"))


@pytest.mark.parametrize("generation_error,expected_error", [
    ("Failed to authenticate: OAuth session expired", _SubscriptionPreflightError),
    ("Usage limit reached", ConfigurationError),
])
def test_claude_generation_probe_distinguishes_auth_from_other_failures(
        tmp_path, monkeypatch, generation_error, expected_error):
    config = _isolated_config(tmp_path, agent="claude")
    sandbox = tmp_path / "sandbox"
    for name in ("work", "tmp", "analysis-env", "tool-bin", "runtime"):
        (sandbox / name).mkdir(parents=True, exist_ok=True)
    provider_home = sandbox / "provider-home" / "claude"
    provider_home.mkdir(parents=True)
    runtime = ProviderRuntime(
        tmp_path / "claude", "/workspace/tool/provider/claude",
        "/workspace/tool/provider/claude", "native-executable",
    )
    monkeypatch.setattr(
        "crem_agent.isolated.build_bwrap_command",
        lambda *_args, child=None, **_kwargs: child or ["production"],
    )

    def fake_run(command, **_kwargs):
        if "--help" in command:
            output = "--disable-slash-commands\n--tools"
        elif "status" in command:
            output = json.dumps({
                "loggedIn": True, "authMethod": "claude.ai",
                "apiProvider": "firstParty", "subscriptionType": "pro",
            })
        elif "--print" in command:
            assert command[command.index("--tools") + 1] == ""
            output = json.dumps({"type": "result", "is_error": True,
                                 "result": generation_error})
        else:
            output = "test version"
        return SimpleNamespace(returncode=0, stdout=output)

    monkeypatch.setattr("crem_agent.isolated.subprocess.run", fake_run)
    with pytest.raises(expected_error):
        preflight_isolated_provider(config, sandbox, provider_home, runtime, Path("/usr/bin/bwrap"))


def test_claude_capability_preflight_fails_closed_on_older_cli():
    with pytest.raises(ConfigurationError, match="--disable-slash-commands, --tools"):
        _validate_claude_cli_capabilities("unrelated help", "Bash,Read,Write")


@pytest.mark.parametrize("changes", [
    {"claude_tools": "lóls"},
    {"rollover_context_tokens": -1},
    {"rollover_provider_requests": -1},
])
def test_isolated_config_validates_child_runner_controls(tmp_path, changes):
    config = replace(_isolated_config(tmp_path, agent="claude"), **changes)
    with pytest.raises(ConfigurationError):
        config.validate()


def test_child_streams_events_and_extracts_pretty_cli_envelope(tmp_path, capsys):
    command = [
        "/bin/sh", "-c",
        "printf '%s\\n' '{\"type\":\"event\"}' '{' '  \"ok\": true,' "
        "'  \"result\": {\"status\": \"terminal\"}' '}'",
    ]
    status, result = _run_child(command)
    assert status == 0 and result == {"status": "terminal"}
    assert capsys.readouterr().out.strip() == '{"type":"event"}'


def test_child_passes_private_bwrap_arguments_outside_process_argv(monkeypatch):
    secret = "management-secret-value"
    captured = {}

    class Process:
        stdout = io.StringIO('{\n  "ok": true,\n  "result": {"status": "ok"}\n}\n')

        def wait(self, timeout=None):
            return 0

    def fake_popen(command, **kwargs):
        captured["command"] = command
        captured["payload"] = os.read(kwargs["pass_fds"][0], 4096)
        return Process()

    monkeypatch.setattr("crem_agent.isolated.subprocess.Popen", fake_popen)
    status, result = _run_child(
        ["/usr/bin/bwrap", "--clearenv", "--setenv", "HOME", "/workspace/home",
         "--", "/bin/true"],
        private_bwrap_args=["--setenv", "CREM_AGENT_MANAGEMENT_TOKEN", secret],
    )

    assert status == 0 and result == {"status": "ok"}
    assert secret not in captured["command"]
    assert captured["command"].index("--clearenv") < captured["command"].index("--args")
    assert captured["command"].index("--args") < captured["command"].index("--")
    assert captured["payload"] == (
        b"--setenv\0CREM_AGENT_MANAGEMENT_TOKEN\0management-secret-value\0"
    )


@pytest.mark.parametrize("output", ("", "{\nnot-json\n"))
def test_child_rejects_success_without_valid_result_envelope(output):
    with pytest.raises(StateError, match="without a valid result envelope"):
        _run_child(["/bin/sh", "-c", f"printf %s {json.dumps(output)}"])


def test_service_cleanup_signals_service_before_process_group(monkeypatch):
    calls = []

    class Process:
        pid = 12345

        def is_alive(self):
            return False

        def join(self, timeout=None):
            calls.append(("join", timeout))

    monkeypatch.setattr("crem_agent.isolated.os.kill", lambda pid, sig: calls.append((pid, sig)))
    _terminate_process_group(Process(), timeout=2)
    assert calls[0][0] == 12345
    assert calls[1] == ("join", 2)


def test_service_cleanup_kills_process_group_after_deadline(monkeypatch):
    calls = []

    class Process:
        pid = 12345

        def is_alive(self):
            return True

        def join(self, timeout=None):
            calls.append(("join", timeout))

        def kill(self):
            raise AssertionError("process-group kill should be available")

    monkeypatch.setattr("crem_agent.isolated.os.kill", lambda pid, sig: calls.append((pid, sig)))
    monkeypatch.setattr("crem_agent.isolated.os.killpg", lambda pid, sig: calls.append((pid, sig)))
    _terminate_process_group(Process(), timeout=2)
    assert calls == [
        (12345, signal.SIGTERM), ("join", 2),
        (12345, signal.SIGKILL), ("join", 2),
    ]


def test_service_startup_timeout_reports_redacted_last_readiness_error(monkeypatch, tmp_path):
    class Process:
        exitcode = None

        def is_alive(self):
            return True

    monotonic = iter((0.0, 0.0, 21.0))
    monkeypatch.setattr("crem_agent.isolated.time.monotonic", lambda: next(monotonic))
    monkeypatch.setattr(
        "crem_agent.isolated.rpc_call",
        lambda *_args: (_ for _ in ()).throw(
            StateError("installed source differs; Authorization: Bearer test-secret")
        ),
    )

    with pytest.raises(StateError, match="installed source differs") as error:
        _wait_for_service(tmp_path / "agent.sock", "test-run", Process())
    assert "test-secret" not in str(error.value)
    assert "REDACTED" in str(error.value)


def test_service_startup_exit_reports_child_exit_status(tmp_path):
    class Process:
        exitcode = 1

        def is_alive(self):
            return False

    with pytest.raises(StateError, match=r"exit status 1"):
        _wait_for_service(tmp_path / "agent.sock", "test-run", Process())


def test_new_run_rejects_stale_scratch_without_touching_it(tmp_path, monkeypatch):
    config = _isolated_config(tmp_path, agent="codex")
    stale = config.workspace_root / f"crem-agent-{config.run_id}" / "work" / "analysis.txt"
    stale.parent.mkdir(parents=True)
    stale.write_text("OLD_RUN")
    executable = tmp_path / "bwrap"
    executable.write_text("test")
    monkeypatch.setattr("crem_agent.isolated._regular_executable", lambda *_args: executable)
    monkeypatch.setattr("crem_agent.isolated.preflight_bwrap", lambda _path: None)
    monkeypatch.setattr("crem_agent.isolated._bwrap_provenance", lambda _path: {})
    monkeypatch.setattr("crem_agent.isolated.discover_provider_runtime", lambda *_: None)
    monkeypatch.setattr("crem_agent.isolated.prepare_provider_home", lambda _, home, **kwargs: home.mkdir(mode=0o700, parents=True, exist_ok=True))

    with pytest.raises(ConfigurationError, match="stale scratch exists for a new run"):
        run_isolated(config)

    assert stale.read_text() == "OLD_RUN"
    assert not config.state_root.exists()


def test_unpublished_scratch_retries_then_publishes_and_resumes(tmp_path, monkeypatch):
    config = _isolated_config(tmp_path, agent="codex")
    executable = tmp_path / "bwrap"
    executable.write_text("test")
    monkeypatch.setattr("crem_agent.isolated._regular_executable", lambda *_args: executable)
    monkeypatch.setattr("crem_agent.isolated.preflight_bwrap", lambda _path: None)
    monkeypatch.setattr("crem_agent.isolated._bwrap_provenance", lambda _path: {})
    monkeypatch.setattr("crem_agent.isolated.discover_provider_runtime", lambda *_: None)
    monkeypatch.setattr("crem_agent.isolated.prepare_provider_home", lambda _, home, **kwargs: home.mkdir(mode=0o700, parents=True, exist_ok=True))
    monkeypatch.setattr("crem_agent.isolated._prepare_analysis_environment", lambda _path: None)
    monkeypatch.setattr("crem_agent.isolated._verify_active_site_policy", lambda *_args: {})
    monkeypatch.setattr("crem_agent.isolated._verify_requested_protein_h", lambda *_args: None)

    class Published(Exception):
        pass

    monkeypatch.setattr(
        "crem_agent.isolated._verify_isolation_manifest",
        lambda *_args: (_ for _ in ()).throw(Published()),
    )

    attempts = []

    def fake_preflight(_config, sandbox, *_args, **_kwargs):
        attempts.append(sandbox)
        if len(attempts) == 1:
            raise ConfigurationError("temporary preflight failure")
        return {"structured_output_preflight": {}}

    monkeypatch.setattr("crem_agent.isolated.preflight_isolated_provider", fake_preflight)
    published = config.workspace_root / f"crem-agent-{config.run_id}"

    def private_home(_agent, home, **_kwargs):
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        (home / ".codex").mkdir(mode=0o700)
        (home / ".codex" / "auth.json").write_text("{}")

    monkeypatch.setattr("crem_agent.isolated.prepare_provider_home", private_home)

    with pytest.raises(ConfigurationError, match="temporary preflight failure"):
        run_isolated(config)
    assert not published.exists()
    assert not attempts[0].exists()
    assert not config.state_root.exists()

    def fake_initialize(store, run_id, _config, _seeds, **kwargs):
        staging = store.root / ".test-initialization"
        staging.mkdir(mode=0o700)
        (staging / "metadata").mkdir(mode=0o700)
        kwargs["prepare_private_run"](staging)
        (staging / "run.sqlite").touch()
        (staging / "run.sqlite").chmod(0o600)
        os.replace(staging, store.run_dir(run_id, require_exists=False))

    class FakeService:
        metadata = {"agent_provider": "codex", "agent_model": config.model}

        def __init__(self, *_args):
            pass

        @classmethod
        def resume(cls, *_args, **_kwargs):
            return cls()

    monkeypatch.setattr("crem_agent.isolated.RunStore.initialize", fake_initialize)
    monkeypatch.setattr("crem_agent.isolated.AgentService", FakeService)

    with pytest.raises(Published):
        run_isolated(config)
    assert published.is_dir()
    assert not attempts[1].exists()
    assert (config.state_root / config.run_id / "provider-home").is_dir()
    assert not (published / "provider-home" / "codex").exists()
    analysis = published / "work" / "analysis.txt"
    analysis.write_text("SAME_RUN")

    with pytest.raises(Published):
        run_isolated(config)
    assert attempts[2] == published
    assert analysis.read_text() == "SAME_RUN"


def test_isolated_run_preflights_before_creating_state(tmp_path, monkeypatch):
    config = _isolated_config(tmp_path)
    executable = tmp_path / "executable"
    executable.write_text("x")
    executable.chmod(0o700)
    monkeypatch.setattr("crem_agent.isolated._regular_executable", lambda *_args: executable)
    monkeypatch.setattr(
        "crem_agent.isolated.preflight_bwrap",
        lambda _path: (_ for _ in ()).throw(ConfigurationError("preflight failed")),
    )
    with pytest.raises(ConfigurationError, match="preflight failed"):
        run_isolated(config)
    assert not config.workspace_root.exists()
    assert not config.state_root.exists()


def test_new_run_rejects_stale_scratch_without_touching_it(tmp_path, monkeypatch):
    config = _isolated_config(tmp_path, agent="local")
    stale = config.workspace_root / f"crem-agent-{config.run_id}" / "work" / "analysis.txt"
    stale.parent.mkdir(parents=True)
    stale.write_text("OLD_RUN")
    executable = tmp_path / "bwrap"
    executable.write_text("test")
    monkeypatch.setattr("crem_agent.isolated._regular_executable", lambda *_args: executable)
    monkeypatch.setattr("crem_agent.isolated.preflight_bwrap", lambda _path: None)
    monkeypatch.setattr("crem_agent.isolated._bwrap_provenance", lambda _path: {})

    with pytest.raises(ConfigurationError, match="stale scratch exists for a new run"):
        run_isolated(config)

    assert stale.read_text() == "OLD_RUN"
    assert not config.state_root.exists()


def test_unpublished_scratch_retries_then_publishes_and_resumes(tmp_path, monkeypatch):
    config = _isolated_config(tmp_path, agent="local")
    executable = tmp_path / "bwrap"
    executable.write_text("test")
    monkeypatch.setattr("crem_agent.isolated._regular_executable", lambda *_args: executable)
    monkeypatch.setattr("crem_agent.isolated.preflight_bwrap", lambda _path: None)
    monkeypatch.setattr("crem_agent.isolated._bwrap_provenance", lambda _path: {})
    monkeypatch.setattr("crem_agent.isolated._prepare_analysis_environment", lambda _path: None)
    monkeypatch.setattr("crem_agent.isolated._verify_active_site_policy", lambda *_args: {})
    monkeypatch.setattr("crem_agent.isolated._verify_requested_protein_h", lambda *_args: None)

    class Published(Exception):
        pass

    monkeypatch.setattr(
        "crem_agent.isolated._verify_isolation_manifest",
        lambda *_args: (_ for _ in ()).throw(Published()),
    )

    attempts = []

    def fake_preflight(_config, sandbox, *_args, **_kwargs):
        attempts.append(sandbox)
        if len(attempts) == 1:
            raise ConfigurationError("temporary preflight failure")
        return {"structured_output_preflight": {}}

    monkeypatch.setattr("crem_agent.isolated.preflight_isolated_provider", fake_preflight)
    published = config.workspace_root / f"crem-agent-{config.run_id}"

    with pytest.raises(ConfigurationError, match="temporary preflight failure"):
        run_isolated(config)
    assert not published.exists()
    assert not attempts[0].exists()
    assert not config.state_root.exists()

    def fake_initialize(store, run_id, _config, _seeds, **kwargs):
        staging = store.root / ".test-initialization"
        staging.mkdir(mode=0o700)
        (staging / "metadata").mkdir(mode=0o700)
        kwargs["prepare_private_run"](staging)
        (staging / "run.sqlite").touch()
        (staging / "run.sqlite").chmod(0o600)
        os.replace(staging, store.run_dir(run_id, require_exists=False))

    class FakeService:
        metadata = {"agent_provider": "local", "agent_model": config.model}

        def __init__(self, *_args):
            pass

        @classmethod
        def resume(cls, *_args, **_kwargs):
            return cls()

    monkeypatch.setattr("crem_agent.isolated.RunStore.initialize", fake_initialize)
    monkeypatch.setattr("crem_agent.isolated.AgentService", FakeService)

    with pytest.raises(Published):
        run_isolated(config)
    assert published.is_dir()
    assert not attempts[1].exists()
    assert (config.state_root / config.run_id / "provider-home").is_dir()
    assert not (published / "provider-home" / "local").exists()
    analysis = published / "work" / "analysis.txt"
    analysis.write_text("SAME_RUN")

    with pytest.raises(Published):
        run_isolated(config)
    assert attempts[2] == published
    assert analysis.read_text() == "SAME_RUN"


def test_sqlite_initialization_failure_logs_redacted_traceback_without_masking_error(
        tmp_path, monkeypatch, caplog):
    config = _isolated_config(tmp_path, agent="local")
    executable = tmp_path / "bwrap"
    executable.write_text("test")
    monkeypatch.setattr("crem_agent.isolated._regular_executable", lambda *_args: executable)
    monkeypatch.setattr("crem_agent.isolated.preflight_bwrap", lambda _path: None)
    monkeypatch.setattr("crem_agent.isolated._bwrap_provenance", lambda _path: {})
    monkeypatch.setattr("crem_agent.isolated._prepare_analysis_environment", lambda _path: None)
    monkeypatch.setattr("crem_agent.isolated.preflight_isolated_provider",
                        lambda *_args, **_kwargs: {"structured_output_preflight": {}})

    def fail_initialization(*_args, **_kwargs):
        raise sqlite3.DatabaseError("locking protocol; management_token=synthetic-secret-123")

    monkeypatch.setattr("crem_agent.isolated.RunStore.initialize", fail_initialization)
    with caplog.at_level("ERROR"):
        with pytest.raises(sqlite3.DatabaseError, match="locking protocol"):
            run_isolated(config)

    assert "SQLite failure during initialize-run" in caplog.text
    assert f"run_db={config.state_root / config.run_id / 'run.sqlite'}" in caplog.text
    assert f"crem_db={config.run_config.crem_db}" in caplog.text
    assert "fail_initialization" in caplog.text
    assert "synthetic-secret-123" not in caplog.text
    assert not (config.state_root / config.run_id / "run.sqlite").exists()


@pytest.mark.parametrize("agent", ["codex", "local"])
def test_provider_sandbox_preflight_fails_before_creating_authoritative_state(
        tmp_path, monkeypatch, agent):
    config = _isolated_config(tmp_path, agent=agent)
    executable = tmp_path / "executable"
    executable.write_bytes(b"\x7fELFbinary")
    executable.chmod(0o700)
    monkeypatch.setattr("crem_agent.isolated._regular_executable", lambda *_args: executable)
    monkeypatch.setattr("crem_agent.isolated.preflight_bwrap", lambda _path: None)
    monkeypatch.setattr("crem_agent.isolated._bwrap_provenance", lambda _path: {})
    monkeypatch.setattr("crem_agent.isolated._prepare_analysis_environment", lambda _path: None)
    monkeypatch.setattr("crem_agent.isolated.prepare_provider_home", lambda *_args: None)
    monkeypatch.setattr(
        "crem_agent.isolated.preflight_isolated_provider",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            ConfigurationError("provider preflight failed")
        ),
    )

    with pytest.raises(ConfigurationError, match="provider preflight failed"):
        run_isolated(config)

    assert not config.state_root.exists()


def test_cli_builds_scheduler_neutral_isolated_configuration(tmp_path, monkeypatch, capsys):
    crem = tmp_path / "v2.db"
    crem.touch()
    docking = tmp_path / "target" / "config.yml"
    docking.parent.mkdir()
    docking.write_text("{}")
    protein_h = tmp_path / "target" / "protein_h.pdb"
    protein_h.write_text("ATOM")
    observed = {}

    def fake_run(config):
        observed["config"] = config
        return {"status": "completed"}

    monkeypatch.setattr("crem_agent.cli.run_isolated", fake_run)
    status = cli_main([
        "isolated-run", "--run", "r0", "--workspace", str(tmp_path / "local-scratch"),
        "--crem-db", str(crem), "--docking-config", str(docking),
        "--agent", "claude", "--model", "sonnet", "--effort", "low",
        "--protein-h", str(protein_h),
        "--active-site-margin", "3.5",
        "--input", f"reference/ligand.sdf={crem}",
    ])
    assert status == 0
    config = observed["config"]
    assert config.workspace_root == tmp_path / "local-scratch"
    assert config.state_root == docking.parent.resolve() / "service-runs"
    assert config.scientific_inputs == {
        "protein_h.pdb": protein_h,
        "reference/ligand.sdf": crem,
    }
    assert config.agent == "claude" and config.effort == "low"
    assert config.active_site_margin_angstrom == 3.5
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_cli_preserves_local_vllm_reasoning_effort_in_immutable_config(
        tmp_path, monkeypatch, capsys):
    crem = tmp_path / "v2.db"
    crem.touch()
    observed = {}

    def fake_run(config):
        observed["config"] = config
        return {"status": "completed"}

    monkeypatch.setattr("crem_agent.cli.run_isolated", fake_run)
    status = cli_main([
        "isolated-run", "--run", "gpt-oss-r0",
        "--workspace-root", str(tmp_path / "work"),
        "--state-root", str(tmp_path / "state"),
        "--crem-db", str(crem), "--agent", "local", "--model", "gpt-oss-120b",
        "--local-base-url", "http://127.0.0.1:8000/v1",
        "--local-backend", "vllm", "--effort", "high",
        "--local-max-output-tokens", "8192",
        "--rollover-context-size", "20480",
    ])

    assert status == 0
    config = observed["config"]
    assert config.effort == "high"
    assert config.run_config.agent_provider_config["reasoning_effort"] == "high"
    assert config.run_config.rollover_context_tokens == 20_480
    assert json.loads(capsys.readouterr().out)["ok"] is True


@pytest.mark.parametrize("thinking", [None, False, True])
def test_cli_remote_endpoint_opt_in_reaches_isolated_configuration(
        tmp_path, monkeypatch, capsys, thinking):
    ca_bundle = tmp_path / "ca-certificates.pem"
    ca_bundle.write_text("test CA bundle")
    monkeypatch.setattr("crem_agent.isolated.ssl.get_default_verify_paths",
                        lambda: SimpleNamespace(cafile=str(ca_bundle)))
    crem = tmp_path / "v2.db"
    crem.touch()
    observed = {}
    monkeypatch.setattr("crem_agent.cli.run_isolated", lambda config: observed.update(config=config) or {})
    status = cli_main([
        "isolated-run", "--run", "remote-r0", "--workspace-root", str(tmp_path / "work"),
        "--state-root", str(tmp_path / "state"), "--crem-db", str(crem),
        "--agent", "local", "--model", "gpt-oss-120b",
        "--local-base-url", "https://llm.ai.e-infra.cz/v1", "--local-allow-remote",
        *(["--local-reasoning-api", "openai", "--effort", "low"] if thinking is None
          else ["--local-backend", "metacentrum", "--local-thinking", "on" if thinking else "off"]),
        "--local-preflight-samples", "3", "--local-preflight-max-output-tokens", "512",
        "--local-preflight-multiturn",
    ])
    assert status == 0
    config = observed["config"]
    config.validate()
    assert config.local_allow_remote is True
    assert config.run_config.agent_provider_config["allow_remote"] is True
    if thinking is None:
        assert config.run_config.agent_provider_config["reasoning_api"] == "openai"
        assert "thinking" not in config.run_config.agent_provider_config
    else:
        assert config.local_thinking is thinking
        assert config.run_config.agent_provider_config["thinking"] is thinking
    assert config.run_config.agent_provider_config["preflight_max_output_tokens"] == 512
    assert config.run_config.agent_provider_config["preflight_multiturn"] is True
    command = build_bwrap_command(
        config, tmp_path / "sandbox", tmp_path / "agent.sock", tmp_path / "snapshot",
        tmp_path / "inputs", tmp_path / "provider-home", None, Path("/usr/bin/bwrap"),
    )
    assert "--local-allow-remote" in command
    assert command[command.index("--local-preflight-samples") + 1] == "3"
    if thinking is None:
        assert command[command.index("--local-reasoning-api") + 1] == "openai"
        assert "--local-thinking" not in command
    else:
        assert command[command.index("--local-thinking") + 1] == ("on" if thinking else "off")
    assert command[command.index("--local-preflight-max-output-tokens") + 1] == "512"
    assert "--local-preflight-multiturn" in command
    assert ["--ro-bind", str(ca_bundle), "/workspace/tool/ca-certificates.pem"] == command[
        command.index(str(ca_bundle)) - 1:command.index(str(ca_bundle)) + 2
    ]
    cert_env = command.index("SSL_CERT_FILE")
    assert command[cert_env - 1:cert_env + 2] == [
        "--setenv", "SSL_CERT_FILE", "/workspace/tool/ca-certificates.pem",
    ]
    loopback = build_bwrap_command(
        replace(config, local_base_url="http://127.0.0.1:8000/v1"),
        tmp_path / "sandbox", tmp_path / "agent.sock", tmp_path / "snapshot",
        tmp_path / "inputs", tmp_path / "provider-home", None, Path("/usr/bin/bwrap"),
    )
    assert "SSL_CERT_FILE" not in loopback
    assert str(ca_bundle) not in loopback
    with pytest.raises(ConfigurationError, match="configuration differs"):
        replace(config, local_base_url="https://other.example/v1").validate()
    with pytest.raises(ConfigurationError, match="configuration differs"):
        replace(config, local_preflight_max_output_tokens=256).validate()
    capsys.readouterr()


def test_isolated_resume_rejects_changed_local_reasoning_effort(tmp_path):
    config = _isolated_config(tmp_path, agent="local")
    provider_config = LocalProviderConfig(
        base_url=config.local_base_url or "", model=config.model,
        backend="vllm", reasoning_effort="high",
    ).provenance()
    configured = replace(
        config, effort="high", local_backend="vllm",
        run_config=replace(config.run_config, agent_provider_config=provider_config),
    )

    configured.validate()

    with pytest.raises(ConfigurationError, match="configuration differs"):
        replace(configured, effort="medium").validate()


def test_protein_h_rejects_conflicting_generic_input(tmp_path):
    with pytest.raises(CLIError, match="conflicts with --input"):
        _parse_scientific_inputs(
            [f"protein_h.pdb={tmp_path / 'other.pdb'}"], tmp_path / "protein.pdb"
        )


def test_protein_h_requires_existing_pdb(tmp_path):
    config = _isolated_config(tmp_path)
    wrong_format = tmp_path / "protein_h.mol2"
    wrong_format.write_text("protein")
    with pytest.raises(ConfigurationError, match=r"\.pdb file"):
        replace(config, scientific_inputs={"protein_h.pdb": wrong_format}).validate()
    with pytest.raises(ConfigurationError, match="does not exist"):
        replace(
            config, scientific_inputs={"protein_h.pdb": tmp_path / "missing.pdb"}
        ).validate()


@pytest.mark.parametrize("margin", [float("nan"), float("inf"), float("-inf")])
def test_active_site_margin_must_be_finite(tmp_path, margin):
    config = _isolated_config(tmp_path)
    with pytest.raises(ConfigurationError, match="active-site margin"):
        replace(config, active_site_margin_angstrom=margin).validate()


def test_generated_active_site_name_is_reserved(tmp_path):
    config = _isolated_config(tmp_path)
    supplied = tmp_path / "active-site.pdb"
    supplied.write_text("ATOM")
    with pytest.raises(ConfigurationError, match="reserved"):
        replace(config, scientific_inputs={"active_site.pdb": supplied}).validate()


def test_server_snapshot_hook_runs_only_for_mutations_and_paths_are_aliased(tmp_path):
    class Store:
        def db_path(self, _run_id):
            return tmp_path / "run.sqlite"

    calls = []
    service = SimpleNamespace(metadata={"tool_source_sha256": "UNKNOWN"})
    server = AgentRPCServer(
        tmp_path / "agent.sock", Store(), service_factory=lambda _path: service,
        after_dispatch=lambda run_id, tool, params: calls.append((run_id, tool, params)),
        response_transform=_PathAliases({"/host/private": "/workspace/inputs"}),
    )
    import crem_agent.server as server_module
    original = server_module.dispatch_tool
    try:
        server_module.dispatch_tool = lambda *_args, **_kwargs: {"path": "/host/private/a"}
        result = server.dispatch({"run_id": "r0", "tool": "summary", "params": {}})
        mutation = server.dispatch({
            "run_id": "r0", "tool": "record_custom_analysis", "params": {
                "analysis_type": "TEST", "parameters": {}, "result": {}, "provenance": {},
            },
        })
    finally:
        server_module.dispatch_tool = original
    assert result == {"path": "/workspace/inputs/a"}
    assert mutation == {"path": "/workspace/inputs/a"}
    assert calls == [("r0", "record_custom_analysis", {
        "analysis_type": "TEST", "parameters": {}, "result": {}, "provenance": {},
    })]
    with pytest.raises(ConfigurationError, match="unavailable"):
        AgentRPCServer(
            tmp_path / "agent2.sock", Store(), disabled_tools={"export_readonly_snapshot"}
        ).dispatch({"run_id": "r0", "tool": "export_readonly_snapshot", "params": {}})


def test_runner_managed_tools_require_management_capability(tmp_path, monkeypatch):
    class Store:
        def db_path(self, _run_id):
            return tmp_path / "run.sqlite"

    token = "r" * 43
    authorized = []
    service = SimpleNamespace(
        metadata={"tool_source_sha256": "UNKNOWN"},
        authorize_agent_session=lambda supplied, **kwargs:
            authorized.append((supplied, kwargs)) or "session-auth-0001",
    )
    server = AgentRPCServer(
        tmp_path / "agent.sock", Store(), service_factory=lambda _path: service,
        management_token=token,
    )
    monkeypatch.setattr(
        "crem_agent.server.dispatch_tool",
        lambda _service, tool, params, **_kwargs: {"tool": tool, "params": params},
    )
    request = {
        "run_id": "r0", "tool": "register_provider_session", "params": {
            "session_id": "session-auth-0001", "provider": "codex", "model": "gpt-test",
        },
    }

    with pytest.raises(ConfigurationError, match="runner authentication"):
        server.dispatch(request)
    with pytest.raises(ConfigurationError, match="runner authentication"):
        server.dispatch({**request, "management_token": "w" * 43})
    assert server.dispatch({**request, "management_token": token})["tool"] == (
        "register_provider_session"
    )
    usage_request = {"run_id": "r0", "tool": "get_provider_usage", "params": {}}
    with pytest.raises(ConfigurationError, match="runner authentication"):
        server.dispatch(usage_request)
    assert server.dispatch({
        **usage_request, "management_token": token,
    })["tool"] == "get_provider_usage"
    with pytest.raises(ConfigurationError, match="not accepted"):
        server.dispatch({
            "run_id": "r0", "tool": "summary", "params": {},
            "management_token": token,
        })
    mutation = server.dispatch({
        "run_id": "r0", "tool": "record_custom_analysis",
        "session_token": "s" * 43,
        "params": {
            "analysis_type": "TEST", "parameters": {}, "result": {}, "provenance": {},
        },
    })
    assert mutation["tool"] == "record_custom_analysis"
    assert authorized == [("s" * 43, {
        "allow_latest_retired": False, "allow_checkpointed": False,
    })]


def test_human_progress_reports_task_and_authoritative_counts(capsys):
    status = {
        "iteration": 2,
        "iteration_status": "DOCKING",
        "generation_requests_recorded": 15,
        "crem_products_returned": 37,
        "exploratory_products_returned": 27,
        "path_step_products_returned": 10,
        "candidate_tokens_created": 10,
        "candidate_tokens_expired": 3,
        "unique_candidates_submitted": 10,
        "pending_candidate_dockings": 2,
        "successful_candidate_dockings": 7,
        "failed_candidate_dockings": 1,
        "seed_molecules": 10,
        "required_seeds": 10,
        "missing_seeds": 0,
        "successfully_docked_seeds": 9,
        "best_raw_docking_score": -9.1256,
        "score_direction": "minimize",
        "remaining_budget": 43,
        "maximum_budget": 50,
        "stopped": False,
    }
    service = SimpleNamespace(progress_status=lambda: status)

    _report_service_progress("started", "lta4h-r0", "dock_pending", {"iteration": 2}, service, None)
    _report_service_progress("completed", "lta4h-r0", "dock_pending", {"iteration": 2}, service, None)

    output = capsys.readouterr().out
    assert "task='dock candidate batch' iteration=2 status=started" in output
    assert "iteration=2 phase=DOCKING generation_requests=15 products_returned=37" in output
    assert (
        "products_exploratory=27 products_path_steps=10 candidate_tokens=10 "
        "candidate_tokens_expired=3" in output
    )
    assert "candidates_submitted=10 candidates_docked=7 candidates_failed=1 candidates_pending=2" in output
    assert "best_score=-9.126 direction=minimize" in output
    assert "remaining=43/50 seeds=10/10 docked_seeds=9/10" in output


def test_active_site_status_is_visible_without_loading_file_content(capsys):
    _report_active_site("lta4h-r0", {
        "status": "CREATED", "margin_angstrom": 5.0,
        "selected_atom_count": 321, "selected_residue_count": 27,
    })
    _report_active_site("lta4h-r1", {
        "status": "SKIPPED", "margin_angstrom": 5.0,
        "reason": "docking_box_unavailable",
    })

    output = capsys.readouterr().out
    assert "run=lta4h-r0 stage=active-site-input status=CREATED" in output
    assert "atoms=321 residues=27 path=/workspace/inputs/analysis/active_site.pdb" in output
    assert "run=lta4h-r1 stage=active-site-input status=SKIPPED" in output
    assert "reason=docking_box_unavailable" in output
    assert "ATOM" not in output


def test_human_progress_is_appended_to_persistent_per_run_log(tmp_path):
    status = {
        "iteration": 3,
        "iteration_status": "DOCKING",
        "generation_requests_recorded": 18,
        "crem_products_returned": 42,
        "exploratory_products_returned": 32,
        "path_step_products_returned": 10,
        "candidate_tokens_created": 10,
        "candidate_tokens_expired": 4,
        "unique_candidates_submitted": 10,
        "pending_candidate_dockings": 1,
        "successful_candidate_dockings": 19,
        "failed_candidate_dockings": 2,
        "seed_molecules": 10,
        "required_seeds": 10,
        "missing_seeds": 0,
        "successfully_docked_seeds": 10,
        "best_raw_docking_score": -10.25,
        "score_direction": "minimize",
        "remaining_budget": 31,
        "maximum_budget": 50,
        "stopped": False,
    }
    service = SimpleNamespace(progress_status=lambda: status)
    (tmp_path / "run").mkdir()
    progress_path = tmp_path / "run" / "logs" / "progress.log"
    session_state = tmp_path / "orchestrator.json"
    session_state.write_text(json.dumps({"session_id": "session-1234"}))

    for phase in ("started", "completed"):
        _report_service_progress(
            phase, "lta4h-r0", "dock_pending", {"iteration": 3}, service, None,
            progress_path=progress_path, provider="claude", session_state=session_state,
        )

    lines = progress_path.read_text().splitlines()
    assert len(lines) == 2
    assert "task='dock candidate batch' iteration=3 status=started" in lines[0]
    assert "generation_requests=18 products_returned=42 products_exploratory=32" in lines[1]
    assert "products_path_steps=10" in lines[1]
    assert (
        "candidate_tokens=10 candidate_tokens_expired=4 "
        "candidates_submitted=10 candidates_docked=19" in lines[1]
    )
    assert "best_score=-10.250" in lines[1]
    assert "seeds=10/10 docked_seeds=10/10" in lines[1]
    assert all("provider=claude session=session-1234" in line for line in lines)
    assert progress_path.stat().st_mode & 0o777 == 0o600


def test_provider_usage_is_appended_to_persistent_progress_log(tmp_path):
    (tmp_path / "run").mkdir()
    progress_path = tmp_path / "run" / "logs" / "progress.log"
    session_state = tmp_path / "orchestrator.json"
    session_state.write_text(json.dumps({"session_id": "session-1234"}))

    _report_provider_usage(
        "lta4h-r0", {
            "provider": "claude", "status": "COMPLETE", "complete": True,
            "sessions_count": 2, "records": 2, "input_tokens": 13,
            "cache_write_tokens": 16, "cache_read_tokens": 22, "output_tokens": 26,
            "reasoning_output_tokens": 0, "listed_cost_usd": 1.25,
            "reasoning_output_tokens_source": "unreported",
            "missing_terminal_sessions": 0, "conflicting_terminal_sessions": 0,
        }, progress_path=progress_path, provider="claude", session_state=session_state,
    )

    line = progress_path.read_text().strip()
    assert "stage=provider-usage usage_scope=run-total usage_status=COMPLETE" in line
    assert "usage_sessions=2 usage_records=2" in line
    assert "tokens_input=13 tokens_cache_write=16 tokens_cache_read=22 tokens_output=26" in line
    assert "reasoning_output_tokens_source=unreported" in line
    assert "listed_cost_usd=1.250000" in line
    assert "provider=claude session=session-1234" in line


def test_diversity_feasibility_warnings_are_persistent_and_non_terminal(tmp_path, capsys):
    (tmp_path / "run").mkdir()
    progress_path = tmp_path / "run" / "logs" / "progress.log"
    session_state = tmp_path / "orchestrator.json"
    session_state.write_text(json.dumps({"session_id": "session-1234"}))
    top_status = {
        "feasibility_warnings": [
            {
                "code": "TOP_N_EXCEEDS_DOCKING_BUDGET",
                "top_n": 100,
                "max_successful_dockings": 70,
            },
            {
                "code": "MIN_TOP_SCAFFOLDS_EXCEEDS_DOCKING_BUDGET",
                "min_top_scaffolds": 80,
                "max_successful_dockings": 70,
            },
        ],
    }

    _report_diversity_feasibility(
        "lta4h-r0", top_status, progress_path=progress_path,
        provider="claude", session_state=session_state,
    )

    lines = progress_path.read_text().splitlines()
    assert len(lines) == 2
    assert "code=TOP_N_EXCEEDS_DOCKING_BUDGET" in lines[0]
    assert "max_successful_dockings=70 top_n=100" in lines[0]
    assert "effect=top_set_cannot_become_evaluable terminal=false" in lines[0]
    assert "code=MIN_TOP_SCAFFOLDS_EXCEEDS_DOCKING_BUDGET" in lines[1]
    assert "min_top_scaffolds=80" in lines[1]
    assert "effect=scaffold_target_cannot_be_reached terminal=false" in lines[1]
    assert all("provider=claude session=session-1234" in line for line in lines)
    assert capsys.readouterr().out.count("stage=configuration-warning") == 2


def test_incomplete_provider_usage_is_visible_in_progress_log(capsys):
    _report_provider_usage("lta4h-r0", {
        "provider": "claude", "status": "INCOMPLETE", "complete": False,
        "sessions_count": 2, "records": 1, "missing_terminal_sessions": 1,
        "conflicting_terminal_sessions": 0, "input_tokens": 13,
        "cache_write_tokens": 16, "cache_read_tokens": 22, "output_tokens": 26,
        "reasoning_output_tokens": 0, "listed_cost_usd": 1.25,
    })

    line = capsys.readouterr().out.strip()
    assert "usage_status=INCOMPLETE usage_sessions=2 usage_records=1" in line
    assert "missing_terminal_sessions=1" in line


def test_completed_progress_queries_seed_state_after_commit(run_db, repo, capsys):
    service = AgentService(run_db)
    add_seed(repo, score=None)

    _report_service_progress(
        "completed", "lta4h-r0", "select_crem_seeds", {}, service, None,
    )

    output = capsys.readouterr().out
    assert "task='select seeds' status=completed" in output
    assert "seeds=1/10 docked_seeds=0/1" in output


def test_server_progress_callback_observes_dispatch_boundaries(tmp_path, monkeypatch):
    class Store:
        def db_path(self, _run_id):
            return tmp_path / "run.sqlite"

    service = SimpleNamespace(metadata={"tool_source_sha256": "UNKNOWN"})
    observed = []
    server = AgentRPCServer(
        tmp_path / "agent.sock", Store(), service_factory=lambda _path: service,
        progress_callback=lambda phase, run_id, tool, params, actual, error: observed.append(
            (phase, run_id, tool, params, actual, error)
        ),
    )
    monkeypatch.setattr("crem_agent.server.dispatch_tool", lambda *_args, **_kwargs: {"ok": True})

    server.dispatch({"run_id": "r0", "tool": "summary", "params": {}})

    assert [item[:4] for item in observed] == [
        ("started", "r0", "summary", {}),
        ("completed", "r0", "summary", {}),
    ]
    assert all(item[4] is service and item[5] is None for item in observed)


def test_progress_log_records_exception_class_for_unmapped_failed_tool(tmp_path, capsys):
    progress_path = tmp_path / "run" / "logs" / "progress.log"
    progress_path.parent.mkdir(parents=True)
    _report_service_progress(
        "failed", "lta4h-r0", "record_open_iteration_checkpoint", {"iteration": 1},
        SimpleNamespace(), RuntimeError("fixture"), progress_path=progress_path,
        provider="local", session_state=None,
    )

    output = capsys.readouterr().out
    assert "task='record_open_iteration_checkpoint' iteration=1 status=failed error=RuntimeError" in output
    assert "error=RuntimeError" in progress_path.read_text(encoding="utf-8")


def test_checkpoint_progress_logs_context_and_immutable_threshold(tmp_path, capsys):
    progress_path = tmp_path / "run" / "logs" / "progress.log"
    progress_path.parent.mkdir(parents=True)
    session_state = tmp_path / "orchestrator.json"
    session_state.write_text(json.dumps({
        "session_id": "local-session-0001",
        "last_rollover_projection": {
            "observed_context_tokens": 19_750,
            "projected_context_tokens": 20_612,
            "threshold_tokens": 20_480,
            "reason": "command-result-projection",
        },
    }))
    service = SimpleNamespace(metadata={
        "config_json": json.dumps({"rollover_context_tokens": 20_480}),
    })

    _report_service_progress(
        "started", "lta4h-r0", "record_open_iteration_checkpoint", {
            "iteration": 1, "trigger": "CONTEXT_THRESHOLD",
        }, service, None, progress_path=progress_path, provider="local",
        session_state=session_state,
    )

    output = capsys.readouterr().out
    assert "observed_context_tokens=19750" in output
    assert "projected_context_tokens=20612" in output
    assert "threshold_tokens=20480" in output
    persisted = progress_path.read_text(encoding="utf-8")
    assert "trigger=CONTEXT_THRESHOLD" in persisted
    assert "rollover_reason=command-result-projection" in persisted
    assert "threshold_tokens=20480" in persisted


def test_progress_reporting_failure_does_not_change_tool_result(tmp_path, monkeypatch, caplog):
    class Store:
        def db_path(self, _run_id):
            return tmp_path / "run.sqlite"

    service = SimpleNamespace(metadata={"tool_source_sha256": "UNKNOWN"})
    server = AgentRPCServer(
        tmp_path / "agent.sock", Store(), service_factory=lambda _path: service,
        progress_callback=lambda *_args: (_ for _ in ()).throw(OSError("log unavailable")),
    )
    monkeypatch.setattr("crem_agent.server.dispatch_tool", lambda *_args, **_kwargs: {"ok": True})

    assert server.dispatch({"run_id": "r0", "tool": "summary", "params": {}}) == {"ok": True}
    assert "progress reporting failed" in caplog.text


def test_snapshot_refresh_failure_does_not_turn_committed_mutation_into_failure(tmp_path, monkeypatch):
    class Store:
        def db_path(self, _run_id):
            return tmp_path / "run.sqlite"

    service = SimpleNamespace(metadata={"tool_source_sha256": "UNKNOWN"})
    server = AgentRPCServer(
        tmp_path / "agent.sock", Store(), service_factory=lambda _path: service,
        after_dispatch=lambda *_args: (_ for _ in ()).throw(OSError("snapshot disk full")),
    )
    monkeypatch.setattr("crem_agent.server.dispatch_tool", lambda *_args, **_kwargs: {"committed": True})
    response = server.request_response({
        "run_id": "r0", "tool": "record_custom_analysis", "params": {
            "analysis_type": "TEST", "parameters": {}, "result": {}, "provenance": {},
        },
    })
    assert response["ok"] is True
    assert response["result"] == {"committed": True}
    assert response["warnings"] == [{
        "code": "ANALYSIS_SNAPSHOT_STALE",
        "message": "authoritative operation completed but the read-only analysis snapshot could not be refreshed",
    }]


@pytest.mark.bwrap_integration
@pytest.mark.skipif(
    os.environ.get("CREM_AGENT_RUN_BWRAP_TESTS") != "1",
    reason="set CREM_AGENT_RUN_BWRAP_TESTS=1 on a Linux host with user namespaces",
)
def test_real_bwrap_keeps_exact_inputs_readonly_and_hides_parent(tmp_path):
    bwrap = Path("/usr/bin/bwrap")
    preflight_bwrap(bwrap)
    hidden = tmp_path / "neighbor-secret"
    hidden.write_text("not visible")
    work = tmp_path / "work"
    work.mkdir()
    source = tmp_path / "input.dat"
    source.write_text("scientific input")
    completed = __import__("subprocess").run([
        str(bwrap), "--die-with-parent", "--new-session", "--unshare-user",
        "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--cap-drop", "ALL",
        "--ro-bind", "/usr", "/usr", "--ro-bind", "/bin", "/bin",
        "--ro-bind", "/lib", "/lib", "--ro-bind", "/lib64", "/lib64",
        "--dir", "/workspace", "--bind", str(work), "/workspace/work",
        "--ro-bind", str(source), "/workspace/input.dat", "--tmpfs", "/tmp",
        "--", "/bin/sh", "-c",
        "test -r /workspace/input.dat && ! echo x >>/workspace/input.dat && "
        "cp /workspace/input.dat /workspace/work/copy && echo x >>/workspace/work/copy && "
        "! test -e /neighbor-secret",
    ], capture_output=True, text=True, check=False)
    assert completed.returncode == 0, completed.stderr
    assert (work / "copy").read_text().endswith("x\n")
    assert source.read_text() == "scientific input"


@pytest.mark.bwrap_integration
@pytest.mark.skipif(
    os.environ.get("CREM_AGENT_RUN_BWRAP_TESTS") != "1",
    reason="set CREM_AGENT_RUN_BWRAP_TESTS=1 on a Linux host with user namespaces",
)
def test_concurrent_provider_homes_cannot_see_sibling_canaries(tmp_path, monkeypatch):
    import subprocess

    bwrap = Path("/usr/bin/bwrap")
    preflight_bwrap(bwrap)
    inputs = tmp_path / "shared-inputs"
    inputs.mkdir()
    (inputs / "target.pdb").write_text("scientific input")
    host_home = tmp_path / "host-home"
    for provider, filename in ((".claude", ".credentials.json"),
                               (".codex", "auth.json")):
        directory = host_home / provider
        directory.mkdir(parents=True)
        (directory / filename).write_text('{"test":"credential"}')
        (directory / "history").mkdir()
        (directory / "history" / "old-run").write_text("OLD_RUN_SECRET")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: host_home))
    commands = []
    homes = []
    for run_id, agent, canary in (("run-a", "claude", "RUN_A_SECRET_CANARY"),
                                   ("run-b", "codex", "RUN_B_SECRET_CANARY")):
        config = replace(_isolated_config(tmp_path, agent=agent), run_id=run_id)
        sandbox = tmp_path / "scratch" / f"crem-agent-{run_id}"
        for name in ("work", "tmp", "analysis-env", "tool-bin", "runtime", "state", "service"):
            (sandbox / name).mkdir(parents=True, exist_ok=True)
        (sandbox / "runtime" / "passwd").write_text("agent:x:1:1::/workspace/home:/bin/sh\n")
        (sandbox / "runtime" / "group").write_text("agent:x:1:\n")
        snapshot = sandbox / "state" / "run.sqlite3"
        snapshot.touch()
        socket = sandbox / "service" / "agent.sock"
        socket.touch()
        home = tmp_path / "persistent" / "service-runs" / run_id / "provider-home"
        home.parent.mkdir(parents=True)
        prepare_provider_home(agent, home)
        (home / "private_canary").write_text(canary)
        homes.append(home)
        script = """import os, pathlib, sys, time
home = pathlib.Path(os.environ['HOME'])
assert str(home) == '/workspace/home'
assert (home / 'private_canary').read_text() == sys.argv[1]
assert not pathlib.Path(sys.argv[2]).exists()
assert not pathlib.Path(sys.argv[3]).exists()
assert not pathlib.Path('/workspace/run-a').exists()
assert not pathlib.Path('/workspace/run-b').exists()
provider_state = home / ('.claude' if sys.argv[4] == 'claude' else '.codex')
assert (provider_state / ('.credentials.json' if sys.argv[4] == 'claude' else 'auth.json')).is_file()
assert not (provider_state / 'history').exists()
assert not (home / ('.codex' if sys.argv[4] == 'claude' else '.claude')).exists()
assert (pathlib.Path('/workspace/inputs') / 'target.pdb').read_text() == 'scientific input'
try:
    (pathlib.Path('/workspace/inputs') / 'target.pdb').write_text('changed')
except OSError:
    pass
else:
    raise AssertionError('shared input writable')
(home / 'private_cache').write_text(sys.argv[1])
pathlib.Path('/workspace/work/analysis.txt').write_text(sys.argv[1])
time.sleep(0.3)
print(sys.argv[1])
"""
        commands.append((config, sandbox, socket, snapshot, home, script, canary))
    processes = []
    for index, (config, sandbox, socket, snapshot, home, script, canary) in enumerate(commands):
        command = build_bwrap_command(
            config, sandbox, socket, snapshot, inputs, home, None, bwrap,
            child=["/workspace/tool/env/bin/python", "-c", script,
                   canary, str(homes[1 - index]), str(host_home), config.agent],
        )
        processes.append(subprocess.Popen(command, stdout=subprocess.PIPE,
                                          stderr=subprocess.PIPE, text=True))
    for process, (_, sandbox, _, _, home, _, canary) in zip(processes, commands):
        stdout, stderr = process.communicate(timeout=30)
        assert process.returncode == 0, stderr
        assert stdout.strip() == canary
        assert (home / "private_cache").read_text() == canary
        assert (sandbox / "work" / "analysis.txt").read_text() == canary
    assert (inputs / "target.pdb").read_text() == "scientific input"


def test_sandbox_child_receives_the_trimmed_claude_tool_surface(tmp_path):
    """The in-sandbox `crem-agent run` must carry the pinned built-in tool surface."""
    config = replace(_isolated_config(tmp_path, agent="claude"), claude_tools="Bash,Read")
    sandbox = tmp_path / "scratch" / "crem-agent-target-r0"
    for name in ("work", "tmp", "analysis-env", "tool-bin"):
        (sandbox / name).mkdir(parents=True, exist_ok=True)
    snapshot = sandbox / "state" / "run.sqlite3"
    snapshot.parent.mkdir()
    snapshot.touch()
    inputs = tmp_path / "persistent" / "service-runs" / "target-r0" / "inputs"
    inputs.mkdir(parents=True)
    socket_dir = sandbox / "service-host"
    socket_dir.mkdir()
    provider_home = sandbox / "provider-home" / "claude"
    provider_home.mkdir(parents=True)
    provider = tmp_path / "claude"
    provider.write_bytes(b"\x7fELFbinary")
    provider_runtime = discover_provider_runtime("claude", provider)

    command = build_bwrap_command(
        config, sandbox, socket_dir / "agent.sock", snapshot, inputs,
        provider_home, provider_runtime, Path("/usr/bin/bwrap"),
    )
    assert command[command.index("--claude-tools") + 1] == "Bash,Read"
    # It is an argument to the sandboxed crem-agent run child, not to bwrap itself.
    assert command.index("--claude-tools") > command.index("--")


def test_sandbox_child_defaults_to_the_trimmed_tool_surface(tmp_path):
    config = _isolated_config(tmp_path, agent="claude")
    assert config.claude_tools == "Bash,Read,Write"


def test_private_directory_cleanup_exhaustion_is_bounded(tmp_path, monkeypatch):
    directory = tmp_path / "private"
    directory.mkdir()
    attempts = []
    monkeypatch.setattr("crem_agent.isolated.time.sleep", lambda _: None)

    def busy(path):
        attempts.append(path)
        raise OSError(errno.EBUSY, "busy", path)

    monkeypatch.setattr("crem_agent.isolated.shutil.rmtree", busy)
    with pytest.raises(OSError):
        _remove_private_directory(directory)
    assert len(attempts) == 10
    assert directory.is_dir()


def test_preflight_failure_diagnostic_redacts_provider_secrets(monkeypatch):
    from crem_agent.isolated import _run_sandbox_preflight_command

    monkeypatch.setattr(
        'crem_agent.isolated.subprocess.run',
        lambda *args, **kwargs: SimpleNamespace(
            returncode=1, stdout='provider rejected api_key=synthetic-secret-123456',
        ),
    )
    with pytest.raises(ConfigurationError) as error:
        _run_sandbox_preflight_command(['/usr/bin/true'], 'local-model')
    assert 'synthetic-secret-123456' not in str(error.value)
    assert 'provider rejected' in str(error.value)
    assert 'REDACTED' in str(error.value)


def test_job_service_factory_receives_launch_cpu_allocation(tmp_path, run_db, monkeypatch):
    from crem_agent.isolated import _serve_job

    observed = {}
    monkeypatch.setattr("crem_agent.isolated.os.setsid", lambda: None)
    monkeypatch.setattr("crem_agent.isolated._set_parent_death_signal", lambda _: None)
    monkeypatch.setattr("crem_agent.isolated.signal.signal", lambda *_: None)
    monkeypatch.setattr("crem_agent.isolated.RunStore", lambda *_a, **_k:
                        SimpleNamespace(db_path=lambda _run: run_db))

    class Server:
        def __init__(self, *_args, **kwargs):
            observed["service"] = kwargs["service_factory"](run_db)
            observed["bound_run"] = kwargs["bound_run_id"]

        def serve_forever(self):
            pass

    monkeypatch.setattr("crem_agent.isolated.AgentRPCServer", Server)
    _serve_job(tmp_path / "agent.sock", tmp_path, tmp_path, "test-run",
               tmp_path / "snapshot", {}, os.getppid(), tmp_path / "progress.log",
               "claude", tmp_path / "orchestrator.json", "m" * 32, 32)
    assert observed["service"].ncpu == 32
    assert observed["service"].metadata["ncpu"] == 8
    assert observed["bound_run"] == "test-run"
