"""CLI and isolation forwarding for the optional local typed-action interface."""

from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from crem_agent.cli import main
from crem_agent.autonomous import AutonomousConfig
from crem_agent.errors import ConfigurationError
from crem_agent.isolated import build_bwrap_command, preflight_isolated_provider


@pytest.mark.parametrize("disabled", [False, True])
def test_run_forwards_reminder_policy(monkeypatch, disabled):
    captured = {}
    monkeypatch.setattr("crem_agent.cli.run_autonomous",
                        lambda config: captured.update(config=config) or {})
    args = ["run", "--run", "reminder-test", "--agent", "local", "--model", "test-model",
            "--local-base-url", "http://127.0.0.1:8000/v1", "--local-tool-mode", "structured-tool"]
    if disabled:
        args.append("--no-local-progress-reminders")
    assert main(args) == 0
    captured["config"].validate()
    assert captured["config"].local_progress_reminders is (not disabled)


@pytest.mark.parametrize("disabled", [False, True])
def test_isolated_runner_forwards_reminder_policy_without_changing_provider(tmp_path, monkeypatch, disabled):
    captured = {}
    database = tmp_path / "v2.db"
    database.touch()
    monkeypatch.setattr("crem_agent.cli.run_isolated",
                        lambda config: captured.update(config=config) or {})
    args = ["isolated-run", "--run", "reminder-test", "--workspace-root", str(tmp_path / "work"),
            "--state-root", str(tmp_path / "state"), "--crem-db", str(database),
            "--agent", "local", "--model", "test-model",
            "--local-base-url", "http://127.0.0.1:8000/v1", "--local-tool-mode", "structured-tool"]
    if disabled:
        args.append("--no-local-progress-reminders")
    assert main(args) == 0
    config = captured["config"]
    config.validate()
    assert config.local_progress_reminders is (not disabled)
    assert "local_progress_reminders" not in config.run_config.agent_provider_config
    assert config.local_timeout_seconds == 10_800.0
    command = build_bwrap_command(config, tmp_path / "sandbox", tmp_path / "agent.sock",
                                  tmp_path / "snapshot", tmp_path / "inputs", tmp_path / "provider-home",
                                  None, Path("/usr/bin/bwrap"))
    assert ("--no-local-progress-reminders" in command) is disabled


def test_reminder_policy_rejects_invalid_values_and_hosted_use():
    with pytest.raises(ConfigurationError, match="boolean"):
        AutonomousConfig(run_id="test", local_progress_reminders=1).validate()
    with pytest.raises(ConfigurationError, match="requires --agent local|require --agent local"):
        AutonomousConfig(run_id="test", agent="codex", local_progress_reminders=False).validate()


@pytest.mark.parametrize("mode", [None, "structured-command", "structured-tool"])
def test_initialize_records_local_tool_mode(tmp_path, monkeypatch, mode):
    captured = {}
    monkeypatch.setattr("crem_agent.cli._initialize",
                        lambda config, seeds: captured.update(config=config) or {})
    args = ["initialize_run", "--output", str(tmp_path / "run.sqlite"),
            "--crem-db", str(tmp_path / "v2.db"), "--agent-provider", "local",
            "--agent-model", "test-model", "--local-base-url", "http://127.0.0.1:8000/v1"]
    if mode:
        args += ["--local-tool-mode", mode]
    assert main(args) == 0
    assert captured["config"].agent_provider_config["tool_mode"] == (mode or "structured-command")


@pytest.mark.parametrize("mode", [None, "structured-command", "structured-tool"])
def test_run_forwards_local_tool_mode(monkeypatch, mode):
    captured = {}
    monkeypatch.setattr("crem_agent.cli.run_autonomous",
                        lambda config: captured.update(config=config) or {})
    args = ["run", "--run", "typed-test", "--agent", "local", "--model", "test-model",
            "--local-base-url", "http://127.0.0.1:8000/v1"]
    if mode:
        args += ["--local-tool-mode", mode]
    assert main(args) == 0
    config = captured["config"]
    config.validate()
    assert config.local_tool_mode == (mode or "structured-command")


@pytest.mark.parametrize("mode", [None, "structured-command", "structured-tool"])
def test_isolated_mode_validates_and_reaches_child(tmp_path, monkeypatch, mode):
    captured = {}
    crem = tmp_path / "v2.db"
    crem.touch()
    monkeypatch.setattr("crem_agent.cli.run_isolated",
                        lambda config: captured.update(config=config) or {})
    args = ["isolated-run", "--run", "typed-test", "--workspace-root", str(tmp_path / "work"),
            "--state-root", str(tmp_path / "state"), "--crem-db", str(crem),
            "--agent", "local", "--model", "test-model",
            "--local-base-url", "http://127.0.0.1:8000/v1"]
    if mode:
        args += ["--local-tool-mode", mode]
    assert main(args) == 0
    config = captured["config"]
    config.validate()
    expected = mode or "structured-command"
    assert config.local_tool_mode == expected
    assert config.run_config.agent_provider_config["tool_mode"] == expected
    command = build_bwrap_command(
        config, tmp_path / "sandbox", tmp_path / "agent.sock", tmp_path / "snapshot",
        tmp_path / "inputs", tmp_path / "provider-home", None, Path("/usr/bin/bwrap"),
    )
    assert command[command.index("--local-tool-mode") + 1] == expected
    other = "structured-command" if expected == "structured-tool" else "structured-tool"
    with pytest.raises(ConfigurationError, match="configuration differs"):
        replace(config, local_tool_mode=other).validate()
    preflight_configs = []

    def fake_preflight(command, purpose, **kwargs):
        if purpose == "local-provider":
            preflight_configs.append(json.loads(command[-1]))
        return SimpleNamespace(returncode=0, stdout='{"ok": true, "result": {}}')

    monkeypatch.setattr("crem_agent.isolated._run_sandbox_preflight_command", fake_preflight)
    preflight_isolated_provider(
        config, tmp_path / "sandbox", tmp_path / "provider-home", None, Path("/usr/bin/bwrap"),
    )
    assert len(preflight_configs) == 1
    assert preflight_configs[0]["tool_mode"] == expected


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_initialize_rejects_hosted_typed_mode(tmp_path, monkeypatch, agent):
    def unexpected(*args):
        pytest.fail("hosted typed mode must fail before initialization")

    monkeypatch.setattr("crem_agent.cli._initialize", unexpected)
    assert main([
        "initialize_run", "--output", str(tmp_path / "run.sqlite"),
        "--crem-db", str(tmp_path / "v2.db"), "--agent-provider", agent,
        "--local-tool-mode", "structured-tool",
    ]) == 2


@pytest.mark.parametrize("override, expected", [(None, 10_800.0), (60, 60.0)])
def test_cli_forwards_three_hour_timeout_and_explicit_override(monkeypatch, override, expected):
    captured = {}
    monkeypatch.setattr("crem_agent.cli.run_autonomous",
                        lambda config: captured.update(config=config) or {})
    args = ["run", "--run", "timeout-test", "--agent", "local", "--model", "test-model",
            "--local-base-url", "http://127.0.0.1:8000/v1"]
    if override is not None:
        args += ["--local-timeout", str(override)]
    assert main(args) == 0
    assert captured["config"].local_timeout_seconds == expected
