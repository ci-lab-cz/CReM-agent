import gzip
import json

import pytest

from crem_agent.autonomous import AutonomousConfig, AutonomousRunner
from crem_agent.errors import ConfigurationError, LocalProviderError, StateError
from crem_agent.schema import connect
from crem_agent.service import AgentService
from crem_agent.tool_api import dispatch_tool
from conftest import add_candidate, add_seed
from test_local_provider import _provider


def _length_response(usage=None, content=None):
    response = {
        "id": "length-request", "model": "qwen-test",
        "choices": [{"finish_reason": "length", "message": {
            "content": content, "reasoning_content": "PRIVATE_THINKING",
        }}],
    }
    if usage is not None:
        response["usage"] = usage
    return response


def _setup(run_db, repo):
    add_seed(repo)
    with connect(run_db) as conn:
        conn.execute("UPDATE run_metadata SET agent_provider='local',agent_model='qwen-test',max_successful_dockings=30,max_dock_batch=20,session_rollover_every=0")
    return AgentService(run_db), repo.start_iteration("test existing work")["iteration_id"]


def _runner(tmp_path, service, provider):
    runner = AutonomousRunner.__new__(AutonomousRunner)
    runner.config = AutonomousConfig(run_id="length-test", agent="local", model="qwen-test")
    runner.workspace = tmp_path
    runner.state_path = tmp_path / "orchestrator.json"
    runner.event_log = tmp_path / "local-events.jsonl"
    runner.management_token = None
    runner.local_provider = provider
    runner._preflight_subscription = lambda: None
    runner._write_contract = lambda: "read fixed contract"
    runner._call_prefix = lambda: "crem-agent call"
    runner._with_provider_usage = lambda result, *_args: result
    runner._tool_call = lambda tool, params: dispatch_tool(service, tool, params)
    runner._run_local_command = lambda *_args: pytest.fail("partial action was executed")
    return runner


@pytest.mark.parametrize("usage", [None, {
    "prompt_tokens": 123, "completion_tokens": 456,
    "completion_tokens_details": {"reasoning_tokens": 400}, "total_tokens": 579,
    "cache_read_input_tokens": 12, "cache_creation_input_tokens": 34,
}])
@pytest.mark.parametrize("content", [
    None, '{"action":"command","command":"crem-agent', '{"action":"command"}',
    json.dumps({"action": "command", "command": "printf must-not-execute",
                "message": "valid-looking truncated turn", "timeout_seconds": 30}),
])
def test_length_telemetry_survives_archival(tmp_path, run_db, repo, usage, content):
    service, iteration = _setup(run_db, repo)
    runner = _runner(tmp_path, service, _provider(_length_response(usage, content)))
    state = {}
    with pytest.raises(LocalProviderError):
        runner._run_local_turn(state, "test", lambda sid, token: runner._register_provider_session(sid, "qwen-test", token))
    with runner.event_log.open() as stream:
        failure = [json.loads(line) for line in stream][-1]
    telemetry = failure["event"]["details"]["telemetry"]
    assert telemetry == {
        "provider": "local", "model": "qwen-test", "configured_model": "qwen-test",
        "provider_session_id": failure["provider_session_id"], "timestamp": failure["recorded_at"],
        "request_id": "length-request", "finish_reason": "length",
        "input_tokens": 123 if usage else None,
        "output_tokens": 456 if usage else None,
        "reasoning_tokens": 400 if usage else None,
        "total_tokens": 579 if usage else None,
        "cache_read_input_tokens": 12 if usage else None,
        "cache_creation_input_tokens": 34 if usage else None,
        "max_output_tokens": runner.local_provider.config.max_output_tokens,
        "final_text_length": len(content) if content is not None else None,
    }
    archived = []
    for archive in (run_db.parent / "provider-history").glob("*.gz"):
        with gzip.open(archive, "rt") as stream:
            archived.extend(json.loads(line) for line in stream)
    assert archived[-1]["event"] == failure["event"]
    assert "PRIVATE_THINKING" not in json.dumps(archived)
    assert content is None or content not in json.dumps(failure)


def test_runner_recovers_same_partial_iteration_with_fresh_context(tmp_path, run_db, repo):
    service, iteration = _setup(run_db, repo)
    with connect(run_db) as conn:
        conn.execute("UPDATE run_metadata SET property_limits_json=?", (json.dumps({"mw": 1000, "rtb": 50, "logp": 20, "tpsa": 120}),))
    for index in range(20):
        candidate = add_candidate(repo, iteration, "C" * (index + 3) + "O")
        if index < 10:
            repo.set_docking_result(candidate, {"docking_score": -8.0, "mol_block": "pose"})
    with connect(run_db) as conn:
        conn.execute("UPDATE agent_iterations SET status='DOCKING' WHERE iteration_id=?", (iteration,))
        before_mols = [tuple(row) for row in conn.execute("SELECT * FROM mols ORDER BY id")]
        before_tokens = [tuple(row) for row in conn.execute("SELECT * FROM agent_candidate_tokens ORDER BY token")]
    provider = _provider(_length_response(content='{"action":"command","command":"UNEXECUTABLE'))
    complete = provider.complete
    requests = []
    finished = False

    def respond(messages):
        nonlocal finished
        requests.append([dict(message) for message in messages])
        if len(requests) == 1:
            return complete(messages)
        assert len(messages) == 2  # system + bounded continuation, not the failed transcript
        assert "handoff" in messages[1]["content"]
        handoff = service.get_current_handoff()
        assert handoff["open_iteration"] == iteration
        assert len(handoff["handoff"]["iteration_molecules"]) == 20
        assert sum(m["docking_status"] == "SUCCESS" for m in handoff["handoff"]["iteration_molecules"]) == 10
        finished = True
        return {
            "model": "qwen-test", "action": {"action": "yield", "message": "continued"},
            "content": '{"action":"yield","message":"continued"}',
            "usage": {"prompt_tokens": 100, "completion_tokens": 20},
        }

    provider.complete = respond
    runner = _runner(tmp_path, service, provider)
    call = runner._tool_call

    def tool_call(tool, params):
        result = call(tool, params)
        if tool == "inspect_run_state" and finished:
            # End this test harness without mutating or completing scientific work.
            result["stopped"] = True
        return result

    runner._tool_call = tool_call
    assert runner.run()["status"] == "terminal"
    with connect(run_db, readonly=True) as conn:
        assert before_mols == [tuple(row) for row in conn.execute("SELECT * FROM mols ORDER BY id")]
        assert before_tokens == [tuple(row) for row in conn.execute("SELECT * FROM agent_candidate_tokens ORDER BY token")]
        assert conn.execute("SELECT COUNT(*) FROM agent_iterations").fetchone()[0] == 1
        assert conn.execute("SELECT status FROM agent_iterations").fetchone()[0] == "DOCKING"
        sessions = conn.execute("SELECT * FROM agent_provider_sessions ORDER BY rowid").fetchall()
        assert [row["status"] for row in sessions] == ["RETIRED", "ACTIVE"]
        assert sessions[0]["retirement_reason"] == "OUTPUT_LENGTH_EXCEEDED"
        recovery = json.loads(sessions[0]["provider_metadata_json"])["output_length_recovery"]
        assert recovery["attempt"] == 1 and recovery["status"] == "RECOVERED"
        assert recovery["successor_session_id"] == sessions[1]["session_id"]
        assert recovery["checkpoint_id"] == conn.execute("SELECT checkpoint_id FROM agent_session_checkpoints").fetchone()[0]


def test_cap_persists_across_runner_restart_and_resets_for_new_iteration(tmp_path, run_db, repo):
    service, iteration = _setup(run_db, repo)
    # A fresh runner/workspace cannot reset the authoritative allowance.
    for index in range(2):
        workspace = tmp_path / f"restart-{index}"
        workspace.mkdir()
        provider = _provider(_length_response(), _length_response())
        if index == 0:
            complete = provider.complete
            calls = 0

            def interrupted(messages):
                nonlocal calls
                calls += 1
                if calls > 1:
                    raise LocalProviderError("manual restart test", category="SERVER_ERROR")
                return complete(messages)

            provider.complete = interrupted
        runner = _runner(workspace, AgentService(run_db), provider)
        if index == 0:
            with pytest.raises(LocalProviderError):
                runner.run()
        else:
            with pytest.raises(StateError, match="attempted_recoveries=2, cap=2"):
                runner.run()
    with connect(run_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM agent_provider_sessions WHERE retirement_reason='OUTPUT_LENGTH_EXCEEDED'").fetchone()[0] == 2
        active = conn.execute("SELECT session_id FROM agent_provider_sessions WHERE status='ACTIVE'").fetchone()[0]
        conn.execute("UPDATE agent_iterations SET status='ABORTED' WHERE iteration_id=?", (iteration,))
    next_iteration = repo.start_iteration("new iteration")["iteration_id"]
    result = AgentService(run_db).retire_provider_session(active, reason="OUTPUT_LENGTH_EXCEEDED")
    assert result["open_iteration"] == next_iteration
    with connect(run_db, readonly=True) as conn:
        recovery = json.loads(conn.execute("SELECT provider_metadata_json FROM agent_provider_sessions WHERE session_id=?", (active,)).fetchone()[0])["output_length_recovery"]
    assert recovery["attempt"] == 1


def test_default_cap_allows_exactly_two_recoveries(tmp_path, run_db, repo):
    service, _ = _setup(run_db, repo)
    runner = _runner(tmp_path, service, _provider(*[_length_response() for _ in range(3)]))
    with pytest.raises(StateError, match="OUTPUT_LENGTH_EXCEEDED: iteration=1, attempted_recoveries=2, cap=2, provider=local, model=qwen-test"):
        runner.run()
    with connect(run_db, readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM agent_provider_sessions WHERE retirement_reason='OUTPUT_LENGTH_EXCEEDED'").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM agent_session_checkpoints").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM agent_provider_history_events WHERE event_type='local.request.failed'").fetchone()[0] == 3


@pytest.mark.parametrize("category", ["SERVER_ERROR", "AUTHENTICATION_FAILED", "MALFORMED_RESPONSE", "TIMEOUT", "INVALID_ACTION"])
def test_unrelated_errors_do_not_recover(tmp_path, run_db, repo, category):
    service, _ = _setup(run_db, repo)
    provider = _provider()

    def fail(_messages):
        raise LocalProviderError("test failure", category=category)

    provider.complete = fail
    runner = _runner(tmp_path, service, provider)
    with pytest.raises(LocalProviderError):
        runner.run()
    with connect(run_db, readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM agent_session_checkpoints").fetchone()[0] == 0
        assert conn.execute("SELECT status FROM agent_provider_sessions").fetchone()[0] == "ACTIVE"


def test_checkpoint_failure_keeps_session_active(tmp_path, run_db, repo, monkeypatch):
    service, _ = _setup(run_db, repo)
    runner = _runner(tmp_path, service, _provider(_length_response()))

    def fail(*_args, **_kwargs):
        raise StateError("checkpoint persistence failed")

    monkeypatch.setattr(service, "_build_open_iteration_checkpoint", fail)
    with pytest.raises(StateError, match="checkpoint persistence failed"):
        runner.run()
    with connect(run_db, readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM agent_session_checkpoints").fetchone()[0] == 0
        assert conn.execute("SELECT status FROM agent_provider_sessions").fetchone()[0] == "ACTIVE"
        assert conn.execute("SELECT COUNT(*) FROM agent_provider_history_events WHERE event_type='local.recovery.failed'").fetchone()[0] == 1


def test_existing_checkpoint_is_reused_and_checked(run_db, repo, monkeypatch):
    service, iteration = _setup(run_db, repo)
    service.register_provider_session("length-existing-session", "local", "qwen-test")
    service.record_open_iteration_checkpoint(iteration=iteration, trigger="TURN_THRESHOLD", state={
        "current_strategy": {"focus": "test"}, "next_step_priorities": [],
    })
    monkeypatch.setattr(service, "_hard_capacity_recovery_checkpoint", lambda *_a, **_k: pytest.fail("duplicate checkpoint"))
    service.retire_provider_session("length-existing-session", reason="OUTPUT_LENGTH_EXCEEDED")
    with connect(run_db, readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM agent_session_checkpoints").fetchone()[0] == 1


def test_invalid_checkpoint_prevents_retirement(run_db, repo):
    service, iteration = _setup(run_db, repo)
    service.register_provider_session("length-invalid-session", "local", "qwen-test")
    service.record_open_iteration_checkpoint(iteration=iteration, trigger="TURN_THRESHOLD", state={
        "current_strategy": {}, "next_step_priorities": [],
    })
    with connect(run_db) as conn:
        conn.execute("UPDATE agent_session_checkpoints SET checkpoint_sha256='invalid'")
    with pytest.raises(StateError, match="invalid checkpoint"):
        service.retire_provider_session("length-invalid-session", reason="OUTPUT_LENGTH_EXCEEDED")
    with connect(run_db, readonly=True) as conn:
        assert conn.execute("SELECT status FROM agent_provider_sessions").fetchone()[0] == "ACTIVE"


def test_recovery_cli_defaults_and_override():
    from crem_agent.cli import build_parser
    parser = build_parser()
    args = parser.parse_args(["run", "--run", "r"])
    assert args.max_output_length_recoveries_per_iteration == 2
    args = parser.parse_args(["run", "--run", "r", "--max-output-length-recoveries-per-iteration", "0"])
    assert args.max_output_length_recoveries_per_iteration == 0


def test_recovery_disabled_preserves_active_session(tmp_path, run_db, repo):
    from dataclasses import replace
    service, _ = _setup(run_db, repo)
    runner = _runner(tmp_path, service, _provider(_length_response()))
    runner.config = replace(runner.config, max_output_length_recoveries_per_iteration=0)
    with pytest.raises(StateError, match="attempted_recoveries=0, cap=0"):
        runner.run()
    with connect(run_db, readonly=True) as conn:
        assert conn.execute("SELECT status FROM agent_provider_sessions").fetchone()[0] == "ACTIVE"
        assert conn.execute("SELECT COUNT(*) FROM agent_session_checkpoints").fetchone()[0] == 0


@pytest.mark.parametrize("cap", [-1, True, 1.5])
def test_recovery_cap_validation(cap):
    with pytest.raises(ConfigurationError, match="max_output_length_recoveries"):
        AutonomousConfig(run_id="r", max_output_length_recoveries_per_iteration=cap).validate()


def test_invalid_failure_counters_remain_unavailable():
    provider = _provider(_length_response({
        "prompt_tokens": True, "completion_tokens": -1, "total_tokens": "999",
        "completion_tokens_details": {"reasoning_tokens": 2.5},
    }))
    with pytest.raises(LocalProviderError) as caught:
        provider.complete([])
    assert caught.value.details["category"] == "OUTPUT_LENGTH_EXCEEDED"
    telemetry = caught.value.details["telemetry"]
    assert all(telemetry[name] is None for name in (
        "input_tokens", "output_tokens", "total_tokens", "reasoning_tokens",
    ))
