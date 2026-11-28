import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from crem_agent.cli import build_parser, main
from crem_agent.cli_config import parse_run_args
from crem_agent.cli_support import CLIError


@pytest.fixture
def settings(tmp_path):
    path = tmp_path / "run.yml"
    path.write_text("""run: test-r0
workspace_root: ./scratch
state_root: ./state
crem_db: ./v2.db
agent: claude
model: sonnet
effort: low
crem_radius: 3
crem_parameters:
  grow:
    min_atoms: 3
input:
  - grid.txt=inputs/grid.txt
protein_h: inputs/protein_h.pdb
protonation: tools/molgpka.sif
no_session_rollover: true
rollover_context_size: 0
rollover_provider_requests: 0
max_successful_dockings: 70
""")
    return path


def test_yaml_paths_parameters_and_boolean_settings(settings, tmp_path):
    args = parse_run_args(build_parser(), ["isolated-run", "--config", str(settings)])
    assert args.run_id == "test-r0" and args.model == "sonnet"
    assert args.workspace_root == tmp_path / "scratch"
    assert args.crem_db == tmp_path / "v2.db"
    assert args.protein_h == tmp_path / "inputs/protein_h.pdb"
    assert args.protonation == str(tmp_path / "tools/molgpka.sif")
    assert args.input == [f"grid.txt={tmp_path}/inputs/grid.txt"]
    assert args.crem_parameters == {"grow": {"min_atoms": 3}}
    assert args.session_rollover_every == 0 and args.rollover_context_tokens == 0


def test_cli_overrides_yaml_without_rebasing_cli_paths(settings):
    args = parse_run_args(build_parser(), [
        "isolated-run", "--config", str(settings), "--model", "haiku",
        "--crem-db", "cli.db", "--crem-parameters", '{"mutate":{"min_size":2}}',
        "--session-rollover-every", "5", "--input", "extra.txt=cli.txt",
    ])
    assert args.crem_db == Path("cli.db")
    assert args.model == "haiku"
    assert args.session_rollover_every == 5
    assert args.input == ["extra.txt=cli.txt"]
    assert args.crem_parameters == {"mutate": {"min_size": 2}}


def test_numeric_rollover_and_builtin_protonation(settings):
    settings.write_text(settings.read_text().replace("no_session_rollover: true", "session_rollover_every: 2")
                        .replace("tools/molgpka.sif", "molgpka"))
    args = parse_run_args(build_parser(), ["isolated-run", f"--config={settings}"])
    assert args.session_rollover_every == 2 and args.protonation == "molgpka"


def test_abbreviated_cli_override_of_mutually_exclusive_option(settings):
    args = parse_run_args(build_parser(), [
        "isolated-run", "--config", str(settings), "--session-rollover-e", "5"])
    assert args.session_rollover_every == 5


def test_isolated_launch_receives_yaml_settings(settings, tmp_path, monkeypatch):
    captured = {}
    monkeypatch.setattr("crem_agent.cli._run_isolated", lambda config: captured.update(config=config) or {})
    assert main(["isolated-run", "--config", str(settings), "--max-dock-batch", "5"]) == 0
    config = captured["config"]
    assert config.run_config.max_successful_dockings == 70
    assert config.run_config.max_dock_batch == 5
    assert config.run_config.crem_parameters == {"grow": {"min_atoms": 3}}
    assert config.run_config.radius_min == config.run_config.radius_max == 3
    assert config.scientific_inputs["grid.txt"] == tmp_path / "inputs/grid.txt"


def test_checked_in_example_is_valid():
    from crem_agent.crem_parameters import validate_parameters

    example = Path(__file__).parents[1] / "example/run_settings.yml"
    args = parse_run_args(build_parser(), ["isolated-run", "--config", str(example)])
    assert args.agent == "claude" and args.model == "sonnet"
    assert args.max_successful_dockings == 70 and args.n_seeds == 10
    validate_parameters(args.crem_parameters)
    assert set(args.crem_parameters) == {"grow", "mutate", "link", "make_cycle"}


@pytest.mark.parametrize("content", [
    "[]", "", "unknown_setting: 1", "crem_radius: true", "ncpu: 'ten'",
    "crem_radius: 6", "model: 7", "allow_agent_early_stop: true", "allow_agent_early_stop: false",
    "crem_parameters: []", "input: grid.txt=grid.txt", "input: [broken]",
    "model: sonnet\nmodel: haiku", "run: a\nrun_id: b", "config: nested.yml",
    "!!python/object/apply:os.system ['echo unsafe']", "max_ringless_fraction: .nan",
    "agent: unsupported", "model: [",
])
def test_bad_yaml_fails_before_initialization(tmp_path, monkeypatch, capsys, content):
    path = tmp_path / "bad.yml"
    path.write_text(content)
    monkeypatch.setattr("crem_agent.cli._run_isolated", lambda _: pytest.fail("unexpected initialization"))
    assert main(["isolated-run", "--config", str(path)]) == 2
    assert json.loads(capsys.readouterr().out)["error"] == "InvalidArguments"


def test_initialize_run_uses_yaml(settings, tmp_path, monkeypatch):
    settings.write_text("output: result.db\ncrem_db: v2.db\ncrem_radius: 4\n"
                        "crem_parameters: {grow: {min_atoms: 3}}\n")
    captured = {}
    monkeypatch.setattr("crem_agent.cli._initialize", lambda config, seeds: captured.update(config=config) or {})
    assert main(["initialize_run", "--config", str(settings)]) == 0
    config = captured["config"]
    assert config.output_db == tmp_path / "result.db"
    assert config.crem_db == tmp_path / "v2.db"
    assert config.radius_min == config.radius_max == 4
    assert config.crem_parameters == {"grow": {"min_atoms": 3}}


def test_missing_config_is_structured(tmp_path):
    with pytest.raises(CLIError, match="cannot read"):
        parse_run_args(build_parser(), ["isolated-run", "--config", str(tmp_path / "missing.yml")])


def test_no_config_preserves_cli_defaults():
    args = parse_run_args(build_parser(), [
        "initialize_run", "--output", "run.db", "--crem-db", "v2.db"])
    assert args.crem_radius is None and args.crem_parameters == {}
    assert args.session_rollover_every == 0


def test_false_flag_keeps_normal_default(settings):
    settings.write_text(settings.read_text().replace("no_session_rollover: true", "no_session_rollover: false"))
    args = parse_run_args(build_parser(), ["isolated-run", "--config", str(settings)])
    assert args.session_rollover_every == 0


def test_fifo_config_fails_without_blocking(tmp_path):
    path = tmp_path / "settings.yml"
    os.mkfifo(path)
    result = subprocess.run(
        [sys.executable, "-m", "crem_agent.cli", "isolated-run", "--config", str(path)],
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 2
    error = json.loads(result.stdout)
    assert error["error"] == "InvalidArguments" and "regular file" in error["message"]


def test_directory_config_is_rejected(tmp_path):
    with pytest.raises(CLIError, match="regular file"):
        parse_run_args(build_parser(), ["isolated-run", "--config", str(tmp_path)])


@pytest.mark.parametrize("command, options", [
    ("initialize_run", ["--output", "test.db", "--crem-db", "v2.db"]),
    ("isolated-run", ["--run", "test", "--workspace-root", "/tmp/work", "--crem-db", "v2.db", "--model", "test-model"]),
])
def test_removed_early_stop_cli_flag_is_rejected(command, options):
    with pytest.raises(CLIError, match="unrecognized arguments: --allow-agent-early-stop"):
        build_parser().parse_args([command, *options, "--allow-agent-early-stop"])


@pytest.mark.parametrize("override, expected", [(None, 10), (32, 32)])
def test_cpu_launch_setting_uses_cli_then_yaml(settings, monkeypatch, override, expected):
    settings.write_text(settings.read_text() + "ncpu: 10\n")
    captured = {}
    monkeypatch.setattr("crem_agent.cli._run_isolated", lambda args:
                        captured.update(ncpu=args.run_config.ncpu) or {})
    args = ["isolated-run", "--config", str(settings)]
    if override is not None:
        args += ["--ncpu", str(override)]
    assert main(args) == 0
    assert captured["ncpu"] == expected


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_credentials_file_yaml_and_cli_precedence(settings, tmp_path, monkeypatch, agent):
    settings.write_text(settings.read_text() + "agent_credentials_file: profile/credentials.json\n")
    captured = []
    monkeypatch.setattr("crem_agent.cli._run_isolated", lambda config: captured.append(config) or {})
    arguments = ["isolated-run", "--config", str(settings), "--agent", agent]
    assert main(arguments) == 0
    assert captured[-1].agent_credentials_file == tmp_path / "profile/credentials.json"
    assert main([*arguments, "--agent-credentials-file", "selected.json"]) == 0
    assert captured[-1].agent_credentials_file == Path("selected.json")


def test_claude_token_file_yaml_resolves_relative_and_cli_overrides(settings, tmp_path, monkeypatch):
    settings.write_text(settings.read_text()+'claude_oauth_token_file: profile/subscription.token\n')
    captured = []
    monkeypatch.setattr('crem_agent.cli._run_isolated',lambda config:captured.append(config) or {})
    args = ['isolated-run','--config',str(settings),'--agent','claude']
    assert main(args) == 0
    assert captured[-1].claude_oauth_token_file == tmp_path/'profile/subscription.token'
    assert main([*args,'--claude-oauth-token-file','selected.token']) == 0
    assert captured[-1].claude_oauth_token_file == Path('selected.token')


def test_search_strategy_config_round_trip_and_inherited_resume(tmp_path):
    from dataclasses import replace
    from crem_agent.config import RunConfig
    from crem_agent.errors import ConfigurationError
    from crem_agent.service import AgentService, initialize_run

    config = tmp_path / "strategy.yml"
    config.write_text("search_strategy: {mode: scheduled, exploration_fraction: 0.8, transformation_potential: true}\n")
    args = parse_run_args(build_parser(), ["isolated-run", "--config", str(config),
                                          "--run", "test-run", "--workspace-root", str(tmp_path),
                                          "--crem-db", "v2.db", "--model", "test-model"])
    expected = RunConfig(output_db=tmp_path / "run.sqlite", crem_db=Path("v2.db").resolve(),
                         search_strategy=args.search_strategy, n_seeds=1)
    initialize_run(expected)
    resumed = AgentService.resume(expected.output_db, expected=replace(expected, search_strategy=None))
    state = resumed.inspect_run_state()
    assert state["search_strategy"] == args.search_strategy
    assert state["search_phase"]["active_phase"] is None
    with pytest.raises(ConfigurationError, match="restart search_strategy differs"):
        AgentService.resume(expected.output_db, expected=replace(expected, search_strategy={"mode": "original"}))
    from conftest import add_seed

    add_seed(resumed.repo)
    iteration = resumed.start_iteration(phase_decision={"reason": "Compare distinct seed lineages"})
    assert iteration["phase_decision"]["phase"] == "EXPLORATION"
    restarted = AgentService.resume(expected.output_db, expected=expected)
    assert restarted.inspect_run_state()["search_phase"]["active_decision"] == iteration["phase_decision"]
