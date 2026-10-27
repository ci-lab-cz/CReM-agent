"""Behavior of the optional typed JSON action transport and its existing boundary."""
from dataclasses import replace
import json
import os
from pathlib import Path
import shlex
import socket
import sys
import threading

import pytest

from crem_agent.autonomous import AutonomousConfig, AutonomousRunner
from crem_agent.errors import ConfigurationError, HardContextRefusalError, LocalProviderError
from crem_agent.local_tools import LOCAL_AGENT_TOOLS
from crem_agent.tool_api import RUNNER_MANAGED_TOOLS, TOOL_PARAM_SCHEMAS
from test_local_provider import _provider


def _tool(name="inspect_run_state", params=None):
    return {"action": "tool_call", "tool": name, "params": params or {},
            "message": "inspect current evidence", "timeout_seconds": 30}


def _response(action, *, reason="stop"):
    return {"id": "probe", "model": "qwen-test",
            "choices": [{"finish_reason": reason, "message": {"content": json.dumps(action)}}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30}}


def _typed_provider(*responses):
    provider = _provider(*responses)
    provider.config = replace(provider.config, tool_mode="structured-tool")
    return provider


def _runner(tmp_path, provider):
    runner = AutonomousRunner.__new__(AutonomousRunner)
    runner.config = AutonomousConfig(run_id="typed-test", agent="local", local_tool_mode="structured-tool")
    runner.local_provider = provider
    runner.workspace = tmp_path
    runner.state_path = tmp_path / "orchestrator.json"
    runner.event_log = tmp_path / "events.jsonl"
    runner.environment = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    runner._archive_provider_event = lambda *_a, **_kw: None
    runner._call_prefix = lambda: "crem-agent call --run typed-test"
    runner._tool_call = lambda *_a: {"stopped": False, "seeds": 0,
                                    "successfully_docked_seeds": 0, "generation_metrics": {}}
    return runner


def test_typed_actions_require_opt_in_and_length_never_executes():
    action = _tool()
    assert _typed_provider(_response(action)).complete([])["action"] == action
    with pytest.raises(LocalProviderError) as error:
        _provider(_response(action)).complete([])
    assert error.value.details["category"] == "INVALID_ACTION"
    with pytest.raises(LocalProviderError) as error:
        _typed_provider(_response(action, reason="length")).complete([])
    assert error.value.details["category"] == "OUTPUT_LENGTH_EXCEEDED"


@pytest.mark.parametrize("changes", [
    {"tool": "retire_provider_session"}, {"tool": "archive_provider_event"},
    {"tool": "invented"}, {"params": []}, {"params": {"x": float("nan")}},
    {"params": {"x": "\ud800"}},
    {"timeout_seconds": True}, {"timeout_seconds": 361}, {"command": "printf bypass"},
])
def test_invalid_action_envelopes_are_rejected(changes):
    with pytest.raises(LocalProviderError):
        _typed_provider(_response({**_tool(), **changes})).complete([])


def test_schema_uses_existing_tool_types_and_excludes_runner_capabilities():
    schema = _typed_provider().action_schema
    variants = {v["properties"]["tool"]["enum"][0]: v for v in schema["anyOf"][1:]}
    assert set(variants) == LOCAL_AGENT_TOOLS
    assert not set(variants) & RUNNER_MANAGED_TOOLS
    assert "record_agent_state" not in variants  # use the canonical finish_iteration tool
    for name, variant in variants.items():
        params = variant["properties"]["params"]
        required, optional = TOOL_PARAM_SCHEMAS[name]
        assert set(params["properties"]) == (required | optional) - {"fake", "failures"}
        assert required <= set(params["required"])
    selection = variants["select_crem_seeds"]["properties"]["params"]["properties"]["selections"]["items"]
    assert set(selection["required"]) == {"fragment_id", "membership_row_id", "rationale"}
    assert selection["properties"]["rationale"] == {"type": "string", "minLength": 1}
    for name in ["apply_crem_operation", "apply_multistep_path"]:
        assert variants[name]["properties"]["params"]["properties"]["event_key"]["type"] == "string"


def test_invalid_tool_params_return_actionable_feedback_without_execution(tmp_path):
    bad = _tool("select_crem_seeds", {"selections": [{"fragment_id": 1, "membership_row_id": 2}]})
    yield_action = {"action": "yield", "command": "", "message": "correct next action", "timeout_seconds": 30}
    provider = _typed_provider(_response(bad), _response(yield_action))
    runner = _runner(tmp_path, provider)
    runner._run_local_command = lambda *_a: pytest.fail("invalid tool reached execution")
    state = {}
    runner._run_local_turn(state, "test phase", lambda *_a: None)
    feedback = json.loads(state["local_messages"][-2]["content"].split("\n", 1)[1])
    assert feedback["exit_code"] == 1
    assert "rationale" in feedback["output"]


def test_tool_arguments_are_literal_and_existing_session_environment_is_used(tmp_path):
    marker = tmp_path / "injection"
    hostile = f"quotes '\" $({sys.executable} -c 'raise SystemExit') `touch {marker}`\nnewline"
    action = _tool("record_custom_analysis", {
        "analysis_type": "transport-test", "parameters": {}, "result": {"literal": hostile}, "provenance": {},
    })
    runner = _runner(tmp_path, _typed_provider())
    # The capture process substitutes for the CLI; it never executes model data.
    capture = ("import json,os,sys; print(json.dumps({'params':json.load(sys.stdin),"
               "'authenticated':bool(os.environ.get('CREM_AGENT_SESSION_TOKEN'))}))")
    runner._call_prefix = lambda: shlex.join([sys.executable, "-c", capture])
    command = runner._local_tool_command(action)
    result = runner._run_local_command(command, 30, "session-capability-for-test")
    assert result["exit_code"] == 0
    captured = json.loads(result["output"].splitlines()[-1])
    assert captured["params"] == action["params"]
    assert captured["authenticated"] is True
    assert not marker.exists()


@pytest.mark.parametrize("tool,params", [
    ("submit_for_docking", {"iteration": 1}),
    ("apply_multistep_path", {"steps": []}),
    ("apply_multistep_path", {"steps": None, "event_key": "test"}),
    ("apply_multistep_path", {"steps": 7, "event_key": "test"}),
    ("dock_seeds", {"fake": True}),
    ("get_budget_status", {"management_token": "forbidden"}),
])
def test_existing_boundary_rejects_incomplete_or_test_only_params(tmp_path, tool, params):
    runner = _runner(tmp_path, _typed_provider())
    with pytest.raises(ConfigurationError):
        runner._local_tool_command(_tool(tool, params))


@pytest.mark.parametrize("tool,params", [
    ("inspect_target", {"receptor": "/analysis/receptor.pdb"}),
    ("analyze_interactions", {"mol_id": "seed-01", "receptor": "/analysis/receptor.pdb"}),
])
def test_typed_calls_preserve_development_and_isolated_boundaries(tmp_path, tool, params):
    runner = _runner(tmp_path, _typed_provider())
    action = _tool(tool, params)
    with pytest.raises(ConfigurationError, match="filesystem path"):
        runner._local_tool_command(action)
    runner.config = replace(runner.config, local_dev=True, db_path=tmp_path / "run.sqlite")
    command = runner._local_tool_command(action)
    assert "--json-file -" in command
    assert "/analysis/receptor.pdb" in command


def test_typed_schema_is_included_in_initial_hard_context_guard(tmp_path):
    provider = _typed_provider()
    runner = _runner(tmp_path, provider)
    runner.config = replace(runner.config, local_max_context_tokens=2000, local_max_output_tokens=1000)
    with pytest.raises(HardContextRefusalError):
        runner._run_local_turn({}, "small prompt, large schema", lambda *_a: None)
    assert not provider._opener.requests


def test_quoting_expansion_cannot_overflow_command_execution(tmp_path):
    action = _tool("record_custom_analysis", {
        "analysis_type": "large", "parameters": {}, "result": {"text": "'" * 20000}, "provenance": {},
    })
    provider = _typed_provider(_response(action))
    validated = provider.complete([])["action"]
    with pytest.raises(ConfigurationError, match="64 KiB"):
        _runner(tmp_path, provider)._local_tool_command(validated)


def test_preflight_checks_a_typed_action_without_executing_it():
    yield_action = {"action": "yield", "command": "", "message": "ready", "timeout_seconds": 30}
    provider = _typed_provider({"object": "list", "data": [{"id": "qwen-test"}]},
                               _response(yield_action), _response(_tool()), _response(yield_action))
    result = provider.preflight()
    assert result["structured_output_preflight"]["sampled_requests"] == 3
    assert len(provider._opener.requests) == 4  # models + three completions


def test_typed_submission_uses_real_cli_rpc_auth_and_consumes_token_once(tmp_path, run_db, monkeypatch):
    from crem_agent.schema import connect
    from crem_agent.server import AgentRPCServer
    from crem_agent.service import AgentService
    from conftest import add_seed
    from test_critical_guarantees import _fake_path
    from test_rpc_boundary import _store_with_run

    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.bind(str(tmp_path / "probe.sock"))
    except PermissionError:
        pytest.skip("Unix sockets unavailable in execution sandbox")
    finally:
        probe.close()
        (tmp_path / "probe.sock").unlink(missing_ok=True)
    store = _store_with_run(tmp_path, run_db)
    database = store.db_path("test-run")
    with connect(database) as conn:
        conn.execute("UPDATE run_metadata SET agent_provider='local',agent_model='qwen-test',n_seeds=1")
    service = AgentService(database)
    add_seed(service.repo)
    iteration = service.repo.start_iteration()["iteration_id"]
    monkeypatch.setattr(service.crem, "apply_path", _fake_path)
    token = service.apply_path(primary_parent_id="seed-01", steps=[
        {"operation": "grow", "radius": 3, "fragment_row_id": 1},
    ])["candidate_token"]
    manager, capability = "m" * 43, "s" * 43
    server = AgentRPCServer(tmp_path / "agent.sock", store,
                            service_factory=lambda _: service, management_token=manager)
    server.dispatch({"run_id": "test-run", "tool": "register_provider_session", "management_token": manager,
                     "params": {"session_id": "local-typed-test", "provider": "local", "model": "qwen-test",
                                "session_token": capability}})
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if (tmp_path / "agent.sock").exists():
                break
            threading.Event().wait(.01)
        action = _tool("submit_for_docking", {
            "iteration": iteration, "hypothesis_id": None, "candidate_token": token,
            "rationale": "test existing proof", "expected_effect": "test", "event_key": "submit-once",
        })
        runner = _runner(tmp_path, _typed_provider())
        runner.environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
        runner._call_prefix = lambda: shlex.join([
            sys.executable, "-m", "crem_agent.cli", "call", "--run", "test-run",
            "--socket", str(tmp_path / "agent.sock"),
        ])
        command = runner._local_tool_command(action)
        rejected = runner._run_local_command(command, 30, "wrong-session-capability")
        assert rejected["exit_code"] != 0
        assert service.list_ready_candidates(iteration=iteration)["candidates"][0]["candidate_token"] == token
        accepted = runner._run_local_command(command, 30, capability)
        assert accepted["exit_code"] == 0, accepted["output"]
        assert json.loads(accepted["output"][accepted["output"].index("{"):])["ok"] is True
        replay = runner._run_local_command(command, 30, capability)
        assert replay["exit_code"] != 0  # consumed candidate proofs cannot be resubmitted
        with connect(database, readonly=True) as conn:
            assert conn.execute("SELECT COUNT(*) FROM mols WHERE iteration>0").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM agent_actions").fetchone()[0] == 1
            assert conn.execute("SELECT status FROM agent_candidate_tokens WHERE token=?", (token,)).fetchone()[0] == "SUBMITTED"
    finally:
        server.shutdown()
        thread.join(timeout=5)
        assert not thread.is_alive()
