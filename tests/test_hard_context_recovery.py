import json
import sqlite3

import pytest

from crem_agent.autonomous import _atomic_json
from crem_agent.errors import ConfigurationError, HardContextRefusalError, StateError
from crem_agent.schema import connect
from crem_agent.service import AgentService
from conftest import add_candidate, issue_candidate_token
from test_local_provider import _provider
from test_output_length_recovery import _runner, _setup


def _oversized_state(runner, service):
    service.register_provider_session("oversized-session", "local", "qwen-test")
    state = {
        "run_id": runner.config.run_id, "agent": "local",
        "session_id": "oversized-session",
        "observed_context_tokens": (
            runner.config.local_max_context_tokens - runner.config.local_max_output_tokens - 1
        ),
        "local_messages": [
            {"role": "system", "content": "system"},
            {"role": "assistant", "content": "OLD_CONTEXT" * 100},
        ],
    }
    _atomic_json(runner.state_path, state)
    return state


def _scientific_rows(run_db):
    with connect(run_db, readonly=True) as conn:
        return {
            table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
            for table in ("mols", "agent_candidate_tokens", "agent_candidate_shortlist",
                          "agent_actions", "agent_iterations", "agent_hypotheses",
                          "agent_generation_events", "run_metadata")
        }


def _capacity():
    return dict(observed_context_tokens=28_671, projected_context_tokens=29_000,
                threshold_tokens=28_672, provider_requests=1)


@pytest.mark.parametrize("reuse_checkpoint", [False, True])
def test_guard_recovers_partial_iteration_without_scientific_changes(
        tmp_path, run_db, repo, monkeypatch, reuse_checkpoint):
    service, iteration = _setup(run_db, repo)
    first = add_candidate(repo, iteration, "CCCO")
    add_candidate(repo, iteration, "CCCCO")
    repo.set_docking_result(first, {"docking_score": -8.0, "mol_block": "pose"})
    failed = add_candidate(repo, iteration, "CCCCCCO")
    repo.set_docking_result(failed, {"docking_score": None, "error": "fixture failure"})
    unused = issue_candidate_token(repo, parent="seed-01", source_mol_ids=["seed-01"],
                                   path=[], final_smiles="CCCCCO", iteration=iteration)
    with connect(run_db) as conn:
        conn.execute("UPDATE agent_iterations SET status='DOCKING' WHERE iteration_id=?", (iteration,))
        conn.execute("""INSERT INTO agent_candidate_shortlist(iteration_id,source_mol_ids_json,
                        candidate_smiles,proposed_path_json,metrics_json,agent_rank,reason,selected)
                        VALUES (?, '[]', 'CCCO', '[]', '{}', 1, 'existing selection', 1)""", (iteration,))
    before = _scientific_rows(run_db)
    finished = False
    requests = []
    provider = _provider()
    runner = _runner(tmp_path, service, provider)
    _oversized_state(runner, service)
    checkpoint_id = None
    if reuse_checkpoint:
        checkpoint_id = service.record_open_iteration_checkpoint(
            iteration=iteration, trigger="TURN_THRESHOLD",
            state={"current_strategy": {}, "next_step_priorities": []},
        )["checkpoint_id"]
        monkeypatch.setattr(service, "_hard_capacity_recovery_checkpoint",
                            lambda *_a, **_k: pytest.fail("duplicate checkpoint"))

    def respond(messages):
        nonlocal finished
        requests.append(messages)
        # Only the successor may reach complete(); the old context was refused.
        assert len(messages) == 2 and "OLD_CONTEXT" not in json.dumps(messages)
        assert "handoff" in messages[1]["content"]
        with connect(run_db, readonly=True) as conn:
            sessions = conn.execute("SELECT * FROM agent_provider_sessions ORDER BY rowid").fetchall()
            assert [row["status"] for row in sessions] == ["RETIRED", "ACTIVE"]
            assert sessions[0]["retirement_reason"] == "HARD_CONTEXT_REFUSAL"
            recovery = json.loads(sessions[0]["provider_metadata_json"])["hard_context_recovery"]
            assert recovery["iteration_id"] == iteration and recovery["status"] == "RECOVERED"
            assert recovery["successor_session_id"] == sessions[1]["session_id"]
            assert recovery["checkpoint_id"] == conn.execute("SELECT checkpoint_id FROM agent_session_checkpoints").fetchone()[0]
            assert recovery["capacity_evidence"]["projected_context_tokens"] > recovery["capacity_evidence"]["threshold_tokens"]
        assert _scientific_rows(run_db) == before
        handoff = service.get_current_handoff()
        assert handoff["open_iteration"] == iteration
        assert {item["status"] for item in handoff["handoff"]["candidate_tokens"]} == {"READY", "SUBMITTED"}
        if not reuse_checkpoint:
            assert handoff["handoff"]["recovery"]["conversation_state_complete"] is False
        finished = True
        return {"model": "qwen-test", "action": {"action": "yield", "message": "continued"},
                "content": '{"action":"yield","message":"continued"}',
                "usage": {"prompt_tokens": 100, "completion_tokens": 20}}

    provider.complete = respond
    call = runner._tool_call

    def tool_call(tool, params):
        result = call(tool, params)
        if tool == "inspect_run_state" and finished:
            result["stopped"] = True  # End harness, not scientific work.
        return result

    runner._tool_call = tool_call
    assert runner.run()["status"] == "terminal"
    assert len(requests) == 1 and _scientific_rows(run_db) == before
    with connect(run_db, readonly=True) as conn:
        assert conn.execute("SELECT status FROM agent_candidate_tokens WHERE token=?", (unused,)).fetchone()[0] == "READY"
        assert conn.execute("SELECT COUNT(*) FROM agent_session_checkpoints").fetchone()[0] == 1
        if checkpoint_id:
            assert conn.execute("SELECT checkpoint_id FROM agent_session_checkpoints").fetchone()[0] == checkpoint_id


def test_refusal_is_typed_and_request_is_not_sent(tmp_path, run_db, repo):
    service, _ = _setup(run_db, repo)
    provider = _provider()
    provider.complete = lambda *_a: pytest.fail("oversized request sent")
    runner = _runner(tmp_path, service, provider)
    state = _oversized_state(runner, service)
    with pytest.raises(HardContextRefusalError) as raised:
        runner._run_local_turn(state, "continue")
    assert raised.value.error_code == "HARD_CONTEXT_REFUSAL"
    assert raised.value.details["projected_context_tokens"] > raised.value.details["threshold_tokens"]
    assert state["local_messages"][-1]["role"] == "assistant"
    assert json.loads(runner.state_path.read_text())["last_rollover_projection"]["classification"] == "HARD_CONTEXT_REFUSAL"


def test_mid_turn_refusal_preserves_successful_request_count(tmp_path, run_db, repo):
    service, _ = _setup(run_db, repo)
    service.register_provider_session("first-session", "local", "qwen-test")
    provider = _provider()
    calls = []

    def respond(messages):
        calls.append(messages)
        assert len(calls) == 1  # The second, oversized request must not reach complete().
        return {"model": "qwen-test", "action": {
                    "action": "command", "command": "test-command", "timeout_seconds": 1},
                "content": '{"action":"command","command":"test-command"}',
                "usage": {"prompt_tokens": 28_600, "completion_tokens": 20}}

    provider.complete = respond
    runner = _runner(tmp_path, service, provider)
    runner._run_local_command = lambda *_a: {"exit_code": 0, "output": "x" * 4000}
    state = {"session_id": "first-session"}
    with pytest.raises(HardContextRefusalError):
        runner._run_local_turn(state, "continue")
    assert len(calls) == 1
    assert state["provider_requests_since_rollover"] == 1
    assert state["observed_context_tokens"] == 28_600


@pytest.mark.parametrize("fail_insert", [False, True])
def test_checkpoint_failure_does_not_retire(tmp_path, run_db, repo, monkeypatch, fail_insert):
    service, _ = _setup(run_db, repo)
    runner = _runner(tmp_path, service, _provider())
    runner.local_provider.complete = lambda *_a: pytest.fail("request sent")
    _oversized_state(runner, service)
    before = _scientific_rows(run_db)

    def fail(*_a, **_k):
        raise StateError("checkpoint persistence failed")

    if fail_insert:
        with connect(run_db) as conn:
            conn.execute("""CREATE TRIGGER reject_checkpoint BEFORE INSERT ON agent_session_checkpoints
                            BEGIN SELECT RAISE(ABORT, 'checkpoint persistence failed'); END""")
    else:
        monkeypatch.setattr(service, "_build_open_iteration_checkpoint", fail)
    with pytest.raises((StateError, sqlite3.IntegrityError), match="checkpoint persistence failed"):
        runner.run()
    assert _scientific_rows(run_db) == before
    with connect(run_db, readonly=True) as conn:
        assert conn.execute("SELECT status FROM agent_provider_sessions").fetchone()[0] == "ACTIVE"
        assert conn.execute("SELECT COUNT(*) FROM agent_provider_sessions").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM agent_session_checkpoints").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM agent_provider_history_events WHERE event_type='local.recovery.failed'").fetchone()[0] == 1


def test_unrelated_state_error_does_not_recover(tmp_path, run_db, repo):
    service, _ = _setup(run_db, repo)
    provider = _provider()

    def fail(_messages):
        raise StateError("iteration inconsistency")

    provider.complete = fail
    runner = _runner(tmp_path, service, provider)
    with pytest.raises(StateError, match="iteration inconsistency"):
        runner.run()
    with connect(run_db, readonly=True) as conn:
        assert conn.execute("SELECT status FROM agent_provider_sessions").fetchone()[0] == "ACTIVE"
        assert conn.execute("SELECT COUNT(*) FROM agent_session_checkpoints").fetchone()[0] == 0


def test_immediate_refusal_is_bounded_even_after_restart(tmp_path, run_db, repo):
    service, _ = _setup(run_db, repo)
    for _ in range(2):
        runner = _runner(tmp_path, AgentService(run_db), _provider())
        runner.local_provider.complete = lambda *_a: pytest.fail("oversized request sent")
        # Simulate a fixed continuation package that cannot fit even in fresh context.
        runner._write_contract = lambda: "x" * 200_000
        runner._call_prefix = lambda: "x" * 200_000
        with pytest.raises(HardContextRefusalError, match="attempted_recoveries=1, cap=1"):
            runner.run()
        with connect(run_db, readonly=True) as conn:
            assert conn.execute("SELECT COUNT(*) FROM agent_provider_sessions WHERE retirement_reason='HARD_CONTEXT_REFUSAL'").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM agent_provider_sessions").fetchone()[0] == 2
            assert conn.execute("SELECT COUNT(*) FROM agent_session_checkpoints").fetchone()[0] == 1


def test_authoritative_progress_allows_another_recovery(run_db, repo):
    service, iteration = _setup(run_db, repo)
    candidate = add_candidate(repo, iteration, "CCCO")
    service.register_provider_session("first-session", "local", "qwen-test")
    service.retire_provider_session("first-session", reason="HARD_CONTEXT_REFUSAL", **_capacity())
    service.register_provider_session("second-session", "local", "qwen-test")
    # Read-only inspection and an extra checkpoint are NOT scientific progress.
    service.inspect_run_state()
    service.record_open_iteration_checkpoint(iteration=iteration, trigger="TURN_THRESHOLD",
                                            state={"current_strategy": {}, "next_step_priorities": []})
    with pytest.raises(HardContextRefusalError):
        service.retire_provider_session("second-session", reason="HARD_CONTEXT_REFUSAL", **_capacity())
    repo.set_docking_result(candidate, {"docking_score": -8.0, "mol_block": "pose"})
    assert service.retire_provider_session("second-session", reason="HARD_CONTEXT_REFUSAL", **_capacity())["status"] == "RETIRED"


def test_invalid_existing_checkpoint_prevents_retirement(run_db, repo):
    service, iteration = _setup(run_db, repo)
    service.register_provider_session("first-session", "local", "qwen-test")
    service.record_open_iteration_checkpoint(iteration=iteration, trigger="TURN_THRESHOLD",
                                            state={"current_strategy": {}, "next_step_priorities": []})
    with connect(run_db) as conn:
        conn.execute("UPDATE agent_session_checkpoints SET checkpoint_sha256='invalid'")
    with pytest.raises(StateError, match="invalid checkpoint"):
        service.retire_provider_session("first-session", reason="HARD_CONTEXT_REFUSAL", **_capacity())
    with connect(run_db, readonly=True) as conn:
        assert conn.execute("SELECT status FROM agent_provider_sessions").fetchone()[0] == "ACTIVE"


def test_guard_during_normal_checkpoint_uses_recovery(tmp_path, run_db, repo):
    service, _ = _setup(run_db, repo)
    runner = _runner(tmp_path, service, _provider())
    runner.local_provider.complete = lambda *_a: pytest.fail("oversized checkpoint request sent")
    state = _oversized_state(runner, service)
    state["context_rollover_required"] = True  # Proactive rollover first asks for a checkpoint.
    assert runner._checkpoint_and_retire(state, service.inspect_run_state(), "qwen-test", "checkpoint")
    with connect(run_db, readonly=True) as conn:
        assert conn.execute("SELECT retirement_reason FROM agent_provider_sessions").fetchone()[0] == "HARD_CONTEXT_REFUSAL"


def test_refusal_before_iteration_recovers_without_opening_one(run_db, repo):
    service, iteration = _setup(run_db, repo)
    with connect(run_db) as conn:
        conn.execute("DELETE FROM agent_iterations WHERE iteration_id=?", (iteration,))
    before = _scientific_rows(run_db)
    service.register_provider_session("first-session", "local", "qwen-test")
    assert service.retire_provider_session("first-session", reason="HARD_CONTEXT_REFUSAL", **_capacity())["open_iteration"] is None
    service.register_provider_session("second-session", "local", "qwen-test")
    with pytest.raises(HardContextRefusalError):
        service.retire_provider_session("second-session", reason="HARD_CONTEXT_REFUSAL", **_capacity())
    assert _scientific_rows(run_db) == before


def test_new_iteration_has_fresh_allowance(run_db, repo):
    service, iteration = _setup(run_db, repo)
    service.register_provider_session("first-session", "local", "qwen-test")
    service.retire_provider_session("first-session", reason="HARD_CONTEXT_REFUSAL", **_capacity())
    with connect(run_db) as conn:
        conn.execute("UPDATE agent_iterations SET status='ABORTED' WHERE iteration_id=?", (iteration,))
    next_iteration = repo.start_iteration("new work")["iteration_id"]
    service.register_provider_session("second-session", "local", "qwen-test")
    assert service.retire_provider_session("second-session", reason="HARD_CONTEXT_REFUSAL", **_capacity())["open_iteration"] == next_iteration


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_hosted_sessions_are_not_subject_to_hard_recovery(run_db, repo, provider):
    service, _ = _setup(run_db, repo)
    with connect(run_db) as conn:
        conn.execute("UPDATE run_metadata SET agent_provider=?", (provider,))
    service = AgentService(run_db)
    service.register_provider_session("hosted-session", provider, "qwen-test")
    with pytest.raises(ConfigurationError, match="requires a local provider"):
        service.retire_provider_session("hosted-session", reason="HARD_CONTEXT_REFUSAL", **_capacity())
    with connect(run_db, readonly=True) as conn:
        assert conn.execute("SELECT status FROM agent_provider_sessions").fetchone()[0] == "ACTIVE"
