"""Progress advisories preserve scientific state across local restarts/recovery."""
from dataclasses import replace
import json

import pytest

from crem_agent.autonomous import _load_state
from crem_agent.schema import connect
from conftest import add_candidate, issue_candidate_token
from test_hard_context_recovery import _scientific_rows
from test_local_tool_actions import _response, _runner, _typed_provider
from test_output_length_recovery import _runner as service_runner, _setup


def responses(start, count, *, finish=True):
    values = []
    for number in range(start, start + count):
        response = _response({"action": "command", "command": f"analysis-{number}",
                              "message": "Inspect evidence", "timeout_seconds": 30})
        response["id"] = f"request-{number}"
        values.append(response)
    if finish:
        response = _response({"action": "yield", "command": "", "message": "continue", "timeout_seconds": 30})
        response["id"] = f"yield-{start}"
        values.append(response)
    return values


def collect_runner(tmp_path, values):
    runner = _runner(tmp_path, _typed_provider(*values))
    runner.config = replace(runner.config, local_max_context_tokens=131072,
                            local_max_output_tokens=32768)
    archived = []
    runner._archive_provider_event = lambda _sid, event, *_a, **_kw: archived.append(event)
    runner._run_local_command = lambda command, *_a: {
        "exit_code": 0, "timed_out": False, "output": command,
    }
    return runner, archived


def classifications(events):
    return [e["classification"] for e in events if "classification" in e]


def test_two_reminders_without_stopping_and_restart_cannot_reset(tmp_path):
    runner, archived = collect_runner(tmp_path, responses(1, 25))
    state = {}
    runner._run_local_turn(state, "existing contract", lambda sid, _token: state.update(session_id=sid))
    assert classifications(archived) == ["LOCAL_PROGRESS_REMINDER", "LOCAL_PROGRESS_REMINDER"]
    assert len(runner.local_provider._opener.requests) == 26
    persisted = json.loads(runner.state_path.read_text())
    assert persisted["local_progress_advisory"]["actions_without_progress"] == 25
    assert persisted["local_progress_advisory"]["reminders_issued"] == 2
    assert "What evidence is still missing" in persisted["local_messages"][-2]["content"] or any(
        "What evidence is still missing" in m["content"] for m in persisted["local_messages"])
    successor, fresh_events = collect_runner(tmp_path, responses(26, 8))
    successor._run_local_turn(persisted, "resume", lambda *_a: pytest.fail("new session created"))
    assert len(successor.local_provider._opener.requests) == 9
    assert not classifications(fresh_events)
    assert persisted["local_progress_advisory"]["actions_without_progress"] == 33


def test_existing_atomic_state_loader_preserves_reminder_allowance(tmp_path):
    runner, archived = collect_runner(tmp_path, responses(1, 8))
    state = {"run_id": runner.config.run_id, "agent": "local", "model": runner.config.model}
    runner._run_local_turn(state, "test", lambda sid, _token: state.update(session_id=sid))
    reloaded = _load_state(runner.state_path, runner.config)
    assert reloaded["local_progress_advisory"] == state["local_progress_advisory"]
    assert reloaded["local_progress_advisory"]["reminders_issued"] == 1
    assert classifications(archived) == ["LOCAL_PROGRESS_REMINDER"]


def test_disabling_reminders_skips_state_reads_and_preserves_resume_allowance(tmp_path):
    first, first_events = collect_runner(tmp_path, responses(1, 8))
    state = {}
    first._run_local_turn(state, "test", lambda sid, _token: state.update(session_id=sid))
    assert classifications(first_events) == ["LOCAL_PROGRESS_REMINDER"]
    advisory = json.loads(json.dumps(state["local_progress_advisory"]))

    disabled, disabled_events = collect_runner(tmp_path, responses(9, 8))
    disabled.config = replace(disabled.config, local_progress_reminders=False)
    disabled._tool_call = lambda *_a: pytest.fail("disabled reminder policy queried state")
    disabled._run_local_turn(state, "resume without reminders", lambda *_a: pytest.fail("new session"))
    assert not classifications(disabled_events)
    assert state["local_progress_reminders_enabled"] is False
    assert state["local_progress_advisory"] == advisory

    resumed, resumed_events = collect_runner(tmp_path, responses(17, 8))
    state = json.loads(resumed.state_path.read_text())
    resumed._run_local_turn(state, "resume with reminders", lambda *_a: pytest.fail("new session"))
    assert classifications(resumed_events) == ["LOCAL_PROGRESS_REMINDER"]
    assert state["local_progress_reminders_enabled"] is True
    assert state["local_progress_advisory"]["actions_without_progress"] == 16
    assert state["local_progress_advisory"]["reminders_issued"] == 2


def test_durable_progress_resets_but_new_hypotheses_do_not(tmp_path):
    runner, archived = collect_runner(tmp_path, responses(1, 15))
    current = {"seeds": 3, "successfully_docked_seeds": 3, "generation_metrics": {}}
    runner._tool_call = lambda *_a: current
    count = 0

    def execute(command, *_a):
        nonlocal count
        count += 1
        current["hypotheses"] = count
        if count == 7:
            current["generation_metrics"]["candidate_tokens_created"] = 1
        return {"exit_code": 0, "timed_out": False, "output": command}

    runner._run_local_command = execute
    state = {}
    runner._run_local_turn(state, "test", lambda *_a: None)
    assert classifications(archived) == ["LOCAL_PROGRESS_REMINDER"]
    assert state["local_progress_advisory"]["actions_without_progress"] == 8
    assert state["local_progress_advisory"]["fingerprint"]["candidate_tokens_created"] == 1


def test_terminal_command_does_not_emit_a_reminder(tmp_path):
    runner, archived = collect_runner(tmp_path, responses(1, 8, finish=False))
    current = {"stopped": False, "generation_metrics": {}}
    runner._tool_call = lambda *_a: current
    n = 0

    def execute(command, *_a):
        nonlocal n
        n += 1
        current["stopped"] = n == 8
        return {"exit_code": 0, "output": command, "timed_out": False}

    runner._run_local_command = execute
    runner._run_local_turn({}, "test", lambda *_a: None)
    assert not classifications(archived)


def test_default_command_mode_has_no_new_state_checks_or_advisories(tmp_path):
    runner, archived = collect_runner(tmp_path, responses(1, 25))
    runner.config = replace(runner.config, local_tool_mode="structured-command")
    runner.local_provider.config = replace(runner.local_provider.config, tool_mode="structured-command")
    runner._tool_call = lambda *_a: pytest.fail("new progress policy used outside opt-in mode")
    state = {}
    runner._run_local_turn(state, "test", lambda *_a: None)
    assert "local_progress_advisory" not in state and not classifications(archived)


def test_recovery_and_restart_preserve_allowance_and_all_scientific_rows(tmp_path, run_db, repo):
    service, iteration = _setup(run_db, repo)
    molecule = add_candidate(repo, iteration, "CCCO")
    repo.set_docking_result(molecule, {"docking_score": -8.0, "mol_block": "pose"})
    ready = issue_candidate_token(repo, parent="seed-01", source_mol_ids=["seed-01"],
                                  path=[], final_smiles="CCCCO", iteration=iteration)
    before = _scientific_rows(run_db)

    def make(values):
        runner = service_runner(tmp_path, service, _typed_provider(*values))
        runner.config = replace(runner.config, local_tool_mode="structured-tool",
                                local_max_context_tokens=131072, local_max_output_tokens=32768)
        runner._run_local_command = lambda command, *_a: {"exit_code": 0, "output": command, "timed_out": False}
        return runner

    state = {}
    first = make(responses(1, 8))

    def register(sid, token):
        service.register_provider_session(sid, "local", "qwen-test")
        state["session_id"] = sid

    first._run_local_turn(state, "test", register)
    assert state["local_progress_advisory"]["reminders_issued"] == 1
    first._retire_current_session(state, "OUTPUT_LENGTH_EXCEEDED", max_output_length_recoveries_per_iteration=2)
    assert state["local_progress_advisory"]["actions_without_progress"] == 8
    successor = make(responses(9, 8))
    successor._run_local_turn(state, "bounded continuation", register)
    assert state["local_progress_advisory"]["reminders_issued"] == 2
    restarted = make(responses(17, 8))
    state = json.loads(restarted.state_path.read_text())
    restarted._run_local_turn(state, "resume", register)
    assert state["local_progress_advisory"]["actions_without_progress"] == 24
    assert state["local_progress_advisory"]["reminders_issued"] == 2
    assert _scientific_rows(run_db) == before
    with connect(run_db, readonly=True) as conn:
        assert conn.execute("SELECT status FROM agent_candidate_tokens WHERE token=?", (ready,)).fetchone()[0] == "READY"
        assert conn.execute("SELECT COUNT(*) FROM agent_session_checkpoints").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM agent_provider_sessions").fetchone()[0] == 2
