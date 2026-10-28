"""Mid-iteration context rollover and terminal immutable-protocol drift."""
import hashlib
import io
import json

import pytest

from conftest import add_seed
from crem_agent.autonomous import AutonomousConfig, observed_context_tokens
from crem_agent.errors import ConfigurationError, ImmutableProtocolDriftError, StateError
from crem_agent.schema import connect
from crem_agent.service import AgentService
from crem_agent.tool_api import (ALLOWED_TOOLS, RUNNER_MANAGED_TOOLS, dispatch_tool,
                                 validate_tool_params)


SESSION = "session-checkpoint-0001"


def _open_run(run_db, repo, session=SESSION):
    add_seed(repo, "seed-01", "CCO", -5.0)
    with connect(run_db) as conn:
        conn.execute("UPDATE run_metadata SET agent_provider='codex',agent_model='gpt-test'")
    service = AgentService(run_db)
    with connect(run_db) as conn:
        conn.execute(
            """INSERT INTO agent_provider_sessions(session_id,provider,model,status,started_at)
               VALUES (?,'codex','gpt-test','ACTIVE',datetime('now'))""", (session,))
    iteration = repo.start_iteration("observation")["iteration_id"]
    return service, iteration


def _state():
    return {"current_strategy": {"focus": "polar subpocket"},
            "next_step_priorities": ["grow at atom 7"],
            "in_flight": {"tool": "apply_multistep_path", "parent": "seed-01"}}


def _hard_capacity_evidence():
    return {
        "observed_context_tokens": 21_352,
        "projected_context_tokens": 24_810,
        "threshold_tokens": 24_576,
        "provider_requests": 20,
    }


# --- observed context ------------------------------------------------------

def test_observed_context_is_per_request_not_cumulative():
    event = {"message": {"usage": {"input_tokens": 12, "cache_read_input_tokens": 90_000,
                                   "cache_creation_input_tokens": 500, "output_tokens": 700}}}
    assert observed_context_tokens(event) == 90_512  # output is not context
    assert observed_context_tokens({"message": {}}) == 0
    assert observed_context_tokens("not an event") == 0


@pytest.mark.parametrize("state,due", [
    ({"observed_context_tokens": 64_000, "provider_requests_since_rollover": 1}, True),
    ({"observed_context_tokens": 63_999, "provider_requests_since_rollover": 19}, False),
    ({"observed_context_tokens": 1_000, "provider_requests_since_rollover": 20}, True),
])
def test_rollover_trigger_uses_context_with_a_request_fallback(state, due, tmp_path):
    from crem_agent.autonomous import AutonomousRunner
    runner = AutonomousRunner.__new__(AutonomousRunner)
    runner.config = AutonomousConfig(run_id="r", analysis_prefix=_prefix(tmp_path),
                                     rollover_context_tokens=64_000, rollover_provider_requests=20)
    assert runner._context_rollover_due(state) is due


def test_thresholds_are_individually_disableable(tmp_path):
    from crem_agent.autonomous import AutonomousRunner
    runner = AutonomousRunner.__new__(AutonomousRunner)
    runner.config = AutonomousConfig(run_id="r", analysis_prefix=_prefix(tmp_path),
                                     rollover_context_tokens=0, rollover_provider_requests=0)
    assert runner._context_rollover_due(
        {"observed_context_tokens": 10**9, "provider_requests_since_rollover": 10**6}) is False


@pytest.mark.parametrize("context_limit, initial_context, requests, checkpoint_context, expected", [
    (64_000, 64_000, 1, 100, "CONTEXT_THRESHOLD"),
    (64_000, 1_000, 20, 70_000, "TURN_THRESHOLD"),
    (64_000, 64_000, 20, 100, "CONTEXT_THRESHOLD"),
    (0, 10**9, 20, 100, "TURN_THRESHOLD"),
])
def test_checkpoint_prompt_and_retirement_preserve_original_trigger(
        tmp_path, monkeypatch, context_limit, initial_context, requests, checkpoint_context, expected):
    """Provider telemetry during checkpointing cannot change the supplied trigger."""
    from crem_agent.autonomous import AutonomousRunner

    runner = AutonomousRunner.__new__(AutonomousRunner)
    runner.config = AutonomousConfig(run_id="r", analysis_prefix=_prefix(tmp_path),
                                     rollover_context_tokens=context_limit, rollover_provider_requests=20)
    runner.management_token = None
    runner.state_path = tmp_path / "state.json"
    state = {
        "session_id": "session-checkpoint-0001",
        "observed_context_tokens": initial_context,
        "provider_requests_since_rollover": requests,
    }
    run_state = {"latest_iteration": {"iteration_id": 1, "status": "STARTED"}}
    checkpoints = iter((None, {
        "checkpoint_id": 42, "session_id": "session-checkpoint-0001",
    }))
    monkeypatch.setattr(runner, "_checkpoint_record", lambda _iteration: next(checkpoints))
    def checkpoint_turn(_state, prompt, **_kwargs):
        assert f'Set `trigger` to "{expected}" for this checkpoint.' in prompt
        assert prompt.endswith("checkpoint")
        return 0, None, {"observed_context_tokens": checkpoint_context, "provider_requests": 1}

    monkeypatch.setattr(runner, "_run_turn", checkpoint_turn)
    retirement = {}

    def tool_call(tool, params):
        if tool == "retire_provider_session":
            retirement.update(params)
        return {}

    monkeypatch.setattr(runner, "_tool_call", tool_call)
    monkeypatch.setattr(runner, "_retire_local_event_log", lambda _state: None)
    monkeypatch.setattr("crem_agent.autonomous._atomic_json", lambda *_args: None)

    assert runner._checkpoint_and_retire(state, run_state, "gpt-test", "checkpoint") is True
    assert retirement["reason"] == expected


def test_rollover_retires_when_current_session_already_checkpointed(tmp_path, monkeypatch):
    """A checkpoint created in the ordinary turn must not be requested twice."""
    from crem_agent.autonomous import AutonomousRunner

    runner = AutonomousRunner.__new__(AutonomousRunner)
    runner.config = AutonomousConfig(run_id="r", analysis_prefix=_prefix(tmp_path))
    runner.management_token = None
    runner.state_path = tmp_path / "state.json"
    state = {
        "session_id": "session-checkpoint-0001",
        "observed_context_tokens": 22_261,
        "provider_requests_since_rollover": 20,
        "context_rollover_required": True,
        "last_rollover_projection": {
            "reason": "hard-context-capacity",
            "observed_context_tokens": 22_261,
            "projected_context_tokens": 24_810,
            "threshold_tokens": 24_576,
        },
    }
    run_state = {"latest_iteration": {"iteration_id": 2, "status": "DOCKING"}}
    monkeypatch.setattr(runner, "_checkpoint_record", lambda _iteration: {
        "checkpoint_id": 7,
        "kind": "OPEN_ITERATION_CHECKPOINT",
        "open_iteration": 2,
        "session_id": "session-checkpoint-0001",
    })
    monkeypatch.setattr(
        runner, "_run_turn",
        lambda *_args, **_kwargs: pytest.fail("an existing checkpoint must not be repeated"),
    )
    retirement = {}

    def tool_call(tool, params):
        assert tool == "retire_provider_session"
        retirement.update(params)
        return {}

    monkeypatch.setattr(runner, "_tool_call", tool_call)
    monkeypatch.setattr(runner, "_retire_local_event_log", lambda _state: None)

    assert runner._checkpoint_and_retire(
        state, run_state, "gpt-test", "checkpoint",
    ) is True
    assert retirement == {
        "session_id": "session-checkpoint-0001", "reason": "CONTEXT_THRESHOLD",
    }
    assert state["session_id"] is None
    assert state["last_retired_session_id"] == "session-checkpoint-0001"


def test_hard_capacity_retires_without_another_provider_request(tmp_path, monkeypatch):
    """A refused checkpoint request must recover instead of wedging forever."""
    from crem_agent.autonomous import AutonomousRunner

    runner = AutonomousRunner.__new__(AutonomousRunner)
    runner.config = AutonomousConfig(run_id="r", analysis_prefix=_prefix(tmp_path))
    runner.management_token = None
    runner.state_path = tmp_path / "state.json"
    state = {
        "session_id": SESSION,
        "observed_context_tokens": 21_352,
        "provider_requests_since_rollover": 20,
        "context_rollover_required": True,
        "last_rollover_projection": {
            "reason": "hard-context-capacity",
            "observed_context_tokens": 21_352,
            "projected_context_tokens": 24_810,
            "threshold_tokens": 24_576,
        },
    }
    run_state = {"latest_iteration": {"iteration_id": 3, "status": "STARTED"}}
    monkeypatch.setattr(
        runner, "_run_turn",
        lambda *_args, **_kwargs: pytest.fail(
            "hard-cap recovery must not issue another provider request"
        ),
    )
    monkeypatch.setattr(runner, "_checkpoint_record", lambda _iteration: None)
    retirement = {}

    def tool_call(tool, params):
        assert tool == "retire_provider_session"
        retirement.update(params)
        return {}

    monkeypatch.setattr(runner, "_tool_call", tool_call)
    monkeypatch.setattr(runner, "_retire_local_event_log", lambda _state: None)

    assert runner._checkpoint_and_retire(
        state, run_state, "gpt-test", "checkpoint",
    ) is True
    assert retirement == {
        "session_id": SESSION, "reason": "HARD_CONTEXT_CAPACITY",
        **_hard_capacity_evidence(),
    }
    assert state["session_id"] is None
    assert "last_rollover_projection" not in state


def test_rollover_does_not_trust_checkpoint_from_older_session(tmp_path, monkeypatch):
    """Only a checkpoint owned by the active provider session permits retirement."""
    from crem_agent.autonomous import AutonomousRunner

    runner = AutonomousRunner.__new__(AutonomousRunner)
    runner.config = AutonomousConfig(run_id="r", analysis_prefix=_prefix(tmp_path))
    runner.management_token = None
    runner.state_path = tmp_path / "state.json"
    state = {
        "session_id": "session-current",
        "observed_context_tokens": 22_261,
        "provider_requests_since_rollover": 20,
    }
    run_state = {"latest_iteration": {"iteration_id": 2, "status": "DOCKING"}}
    checkpoints = iter((
        {"checkpoint_id": 6, "session_id": "session-older"},
        {"checkpoint_id": 7, "session_id": "session-current"},
    ))
    monkeypatch.setattr(
        runner, "_checkpoint_record", lambda _iteration: next(checkpoints),
    )
    checkpoint_turns = []
    monkeypatch.setattr(
        runner, "_run_turn",
        lambda *_args, **_kwargs: (
            checkpoint_turns.append(True) or
            (0, None, {"observed_context_tokens": 22_300, "provider_requests": 1})
        ),
    )
    retirement = {}

    def tool_call(tool, params):
        assert tool == "retire_provider_session"
        retirement.update(params)
        return {}

    monkeypatch.setattr(runner, "_tool_call", tool_call)
    monkeypatch.setattr(runner, "_retire_local_event_log", lambda _state: None)

    assert runner._checkpoint_and_retire(
        state, run_state, "gpt-test", "checkpoint",
    ) is True
    assert checkpoint_turns == [True]
    assert retirement["session_id"] == "session-current"


def test_rollover_retires_session_when_no_iteration_is_open(tmp_path, monkeypatch):
    """A pre-seed local transcript has no scientific state that needs a checkpoint."""
    from crem_agent.autonomous import AutonomousRunner

    runner = AutonomousRunner.__new__(AutonomousRunner)
    runner.config = AutonomousConfig(
        run_id="r", analysis_prefix=_prefix(tmp_path), agent="local",
        rollover_context_tokens=24_576, rollover_provider_requests=20,
    )
    runner.state_path = tmp_path / "state.json"
    state = {
        "session_id": "session-before-iteration",
        "local_messages": [{"role": "system", "content": "contract"}],
        "observed_context_tokens": 64_000,
        "provider_requests_since_rollover": 20,
    }
    retirement = {}

    def tool_call(tool, params):
        assert tool == "retire_provider_session"
        retirement.update(params)
        return {}

    monkeypatch.setattr(runner, "_tool_call", tool_call)
    monkeypatch.setattr(runner, "_retire_local_event_log", lambda _state: None)

    assert runner._checkpoint_and_retire(
        state, {"latest_iteration": None}, "gpt-test", "checkpoint",
    ) is True
    assert retirement == {
        "session_id": "session-before-iteration", "reason": "CONTEXT_THRESHOLD",
    }
    assert state["session_id"] is None
    assert "local_messages" not in state
    assert state["observed_context_tokens"] == 0
    assert state["provider_requests_since_rollover"] == 0


def test_handoff_detection_uses_authoritative_summary():
    from crem_agent.autonomous import AutonomousRunner

    assert AutonomousRunner._has_authoritative_handoff({
        "current_handoff": {"available": False},
    }) is False
    assert AutonomousRunner._has_authoritative_handoff({
        "current_handoff": {"available": True},
    }) is True


def test_bounded_continuation_is_used_after_retirement_without_handoff():
    from crem_agent.autonomous import AutonomousRunner

    assert AutonomousRunner._needs_bounded_continuation({}, {}) is False
    assert AutonomousRunner._needs_bounded_continuation({}, {
        "current_handoff": {"available": True},
    }) is True
    assert AutonomousRunner._needs_bounded_continuation({}, {
        "current_handoff": {"available": False},
        "last_retired_session": {"session_id": "retired-session"},
    }) is True
    assert AutonomousRunner._needs_bounded_continuation({
        "last_retired_session_id": "retired-session",
    }, {}) is True
    assert AutonomousRunner._needs_bounded_continuation({}, {
        "last_retired_session": {},
    }) is False


def test_progress_fingerprint_ignores_provider_session_rollover():
    from crem_agent.autonomous import AutonomousRunner

    before = {
        "seeds": 0, "latest_iteration": None,
        "active_provider_session": {"session_id": "local-one"},
        "last_retired_session": None,
    }
    after = {
        "seeds": 0, "latest_iteration": None,
        "active_provider_session": {"session_id": "local-two"},
        "last_retired_session": {"session_id": "local-one"},
    }
    assert AutonomousRunner._progress_fingerprint(before) == (
        AutonomousRunner._progress_fingerprint(after)
    )


def _prefix(tmp_path):
    prefix = tmp_path / "analysis"
    (prefix / "bin").mkdir(parents=True, exist_ok=True)
    (prefix / "bin" / "python").write_text("python")
    return prefix


# --- checkpoint ------------------------------------------------------------

def test_checkpoint_captures_open_iteration_and_agent_strategy(run_db, repo):
    service, iteration = _open_run(run_db, repo)
    hypothesis = repo.record_hypothesis(iteration, "grow helps", "better score", {})

    result = service.record_open_iteration_checkpoint(
        iteration=iteration, trigger="CONTEXT_THRESHOLD", state=_state(),
        observed_context_tokens=70_000, provider_requests=12)

    assert result["iteration"] == iteration and result["bytes"] <= 64 * 1024
    handoff = service.get_current_handoff()
    assert handoff["kind"] == "OPEN_ITERATION_CHECKPOINT"
    assert handoff["open_iteration"] == iteration
    inspected = service.inspect_run_state()["current_handoff"]
    assert inspected == {
        "available": True,
        "completed_iteration": None,
        "handoff_sha256": handoff["handoff_sha256"],
    }
    payload = handoff["handoff"]
    # Deterministic parts are rebuilt from SQLite...
    assert payload["open_iteration"]["iteration_id"] == iteration
    assert [h["hypothesis_id"] for h in payload["hypotheses"]] == [hypothesis]
    assert "budget" in payload and "diversity_status" in payload
    # ...and conversation-only parts come from the retiring session.
    assert payload["current_strategy"] == {"focus": "polar subpocket"}
    assert payload["next_step_priorities"] == ["grow at atom 7"]
    assert payload["in_flight"]["tool"] == "apply_multistep_path"


def test_checkpoint_requires_strategy_and_priorities(run_db, repo):
    service, iteration = _open_run(run_db, repo)
    with pytest.raises(ConfigurationError, match="missing required fields"):
        service.record_open_iteration_checkpoint(
            iteration=iteration, trigger="CONTEXT_THRESHOLD", state={"current_strategy": {}})


@pytest.mark.parametrize(("field", "value", "message"), (
    ("current_strategy", "grow", "current_strategy.*object"),
    ("next_step_priorities", {}, "next_step_priorities.*list"),
    ("important_evidence", {}, "important_evidence.*list"),
    ("in_flight", [], "in_flight.*object"),
))
def test_checkpoint_rejects_invalid_nested_state_at_boundary_and_service(
        run_db, repo, field, value, message):
    service, iteration = _open_run(run_db, repo)
    state = _state()
    state[field] = value
    params = {"iteration": iteration, "trigger": "CONTEXT_THRESHOLD", "state": state}

    with pytest.raises(ConfigurationError, match=message):
        validate_tool_params("record_open_iteration_checkpoint", params, isolated=True)
    with pytest.raises(ConfigurationError, match=message):
        service.record_open_iteration_checkpoint(**params)

    with connect(run_db, readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM agent_session_checkpoints").fetchone()[0] == 0


def test_checkpoint_requires_an_open_iteration_and_active_session(run_db, repo):
    service, iteration = _open_run(run_db, repo)
    with pytest.raises(StateError, match="unknown or already complete"):
        service.record_open_iteration_checkpoint(
            iteration=iteration + 99, trigger="TURN_THRESHOLD", state=_state())


def test_retiring_without_a_checkpoint_is_refused(run_db, repo):
    """A failed checkpoint must never strand the open iteration."""
    service, _iteration = _open_run(run_db, repo)
    with pytest.raises(StateError, match="has not checkpointed its open iteration"):
        service.retire_provider_session(SESSION, reason="CONTEXT_THRESHOLD")
    with connect(run_db, readonly=True) as conn:
        assert conn.execute(
            "SELECT status FROM agent_provider_sessions WHERE session_id=?", (SESSION,)
        ).fetchone()[0] == "ACTIVE"


def test_hard_capacity_retirement_synthesizes_audited_checkpoint(run_db, repo):
    """The hard-cap escape preserves authoritative state and marks policy loss."""
    service, iteration = _open_run(run_db, repo)

    retired = service.retire_provider_session(
        SESSION, reason="HARD_CONTEXT_CAPACITY", **_hard_capacity_evidence(),
    )

    assert retired["status"] == "RETIRED"
    assert retired["retirement_reason"] == "HARD_CONTEXT_CAPACITY"
    handoff = service.get_current_handoff()
    assert handoff["kind"] == "OPEN_ITERATION_CHECKPOINT"
    assert handoff["session_id"] == SESSION
    assert handoff["open_iteration"] == iteration
    assert handoff["handoff"]["recovery"] == {
        "mode": "HARD_CONTEXT_CAPACITY",
        "conversation_state_complete": False,
        "source_checkpoint_id": None,
        "capacity_evidence": _hard_capacity_evidence(),
        "instruction": "reconstruct current work from authoritative run state",
    }
    assert handoff["handoff"]["current_strategy"] == {}
    assert handoff["handoff"]["next_step_priorities"] == []
    assert handoff["observed_context_tokens"] == 21_352
    assert handoff["provider_requests"] == 20

    fresh = service.register_provider_session(
        "session-checkpoint-0002", "codex", "gpt-test",
    )
    assert fresh["status"] == "ACTIVE"


def test_hard_capacity_recovery_preserves_latest_checkpoint_strategy(run_db, repo):
    service, iteration = _open_run(run_db, repo)
    first = service.record_open_iteration_checkpoint(
        iteration=iteration, trigger="CONTEXT_THRESHOLD", state=_state(),
    )
    service.retire_provider_session(SESSION, reason="CONTEXT_THRESHOLD")
    second = "session-checkpoint-0002"
    service.register_provider_session(second, "codex", "gpt-test")

    service.retire_provider_session(
        second, reason="HARD_CONTEXT_CAPACITY", **_hard_capacity_evidence(),
    )

    handoff = service.get_current_handoff()["handoff"]
    assert handoff["current_strategy"] == _state()["current_strategy"]
    assert handoff["next_step_priorities"] == _state()["next_step_priorities"]
    assert handoff["in_flight"] == {}
    assert handoff["recovery"]["source_checkpoint_id"] == first["checkpoint_id"]


def test_hard_capacity_recovery_sanitizes_legacy_malformed_strategy(run_db, repo):
    service, iteration = _open_run(run_db, repo)
    first = service.record_open_iteration_checkpoint(
        iteration=iteration, trigger="CONTEXT_THRESHOLD", state=_state(),
    )
    with connect(run_db) as conn:
        row = conn.execute(
            "SELECT checkpoint_json FROM agent_session_checkpoints WHERE checkpoint_id=?",
            (first["checkpoint_id"],),
        ).fetchone()
        payload = json.loads(row["checkpoint_json"])
        payload["current_strategy"] = "legacy malformed strategy"
        payload["next_step_priorities"] = {}
        payload["important_evidence"] = {}
        serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        conn.execute(
            """UPDATE agent_session_checkpoints
               SET checkpoint_json=?,checkpoint_sha256=? WHERE checkpoint_id=?""",
            (serialized, hashlib.sha256(serialized.encode()).hexdigest(), first["checkpoint_id"]),
        )
    service.retire_provider_session(SESSION, reason="CONTEXT_THRESHOLD")
    second = "session-checkpoint-0002"
    service.register_provider_session(second, "codex", "gpt-test")

    service.retire_provider_session(
        second, reason="HARD_CONTEXT_CAPACITY", **_hard_capacity_evidence(),
    )

    handoff = service.get_current_handoff()["handoff"]
    assert handoff["current_strategy"] == {}
    assert handoff["next_step_priorities"] == []
    assert handoff["important_evidence"] == []


def test_hard_capacity_retirement_requires_consistent_evidence(run_db, repo):
    service, _iteration = _open_run(run_db, repo)

    with pytest.raises(ConfigurationError, match="observed_context_tokens"):
        service.retire_provider_session(SESSION, reason="HARD_CONTEXT_CAPACITY")
    with pytest.raises(ConfigurationError, match="must exceed threshold_tokens"):
        service.retire_provider_session(
            SESSION, reason="HARD_CONTEXT_CAPACITY",
            observed_context_tokens=100, projected_context_tokens=200,
            threshold_tokens=200, provider_requests=1,
        )
    with pytest.raises(ConfigurationError, match="only valid"):
        service.retire_provider_session(
            SESSION, reason="CONTEXT_THRESHOLD", **_hard_capacity_evidence(),
        )

    with connect(run_db, readonly=True) as conn:
        assert conn.execute(
            "SELECT status FROM agent_provider_sessions WHERE session_id=?", (SESSION,)
        ).fetchone()[0] == "ACTIVE"


def test_hard_capacity_reason_is_rejected_when_checkpoint_already_exists(run_db, repo):
    service, iteration = _open_run(run_db, repo)
    service.record_open_iteration_checkpoint(
        iteration=iteration, trigger="CONTEXT_THRESHOLD", state=_state(),
    )

    with pytest.raises(StateError, match="unnecessary"):
        service.retire_provider_session(
            SESSION, reason="HARD_CONTEXT_CAPACITY", **_hard_capacity_evidence(),
        )

    with connect(run_db, readonly=True) as conn:
        assert conn.execute(
            "SELECT status FROM agent_provider_sessions WHERE session_id=?", (SESSION,)
        ).fetchone()[0] == "ACTIVE"


def test_checkpoint_then_retire_then_fresh_session_continues_same_iteration(run_db, repo):
    service, iteration = _open_run(run_db, repo)
    service.record_open_iteration_checkpoint(
        iteration=iteration, trigger="CONTEXT_THRESHOLD", state=_state())

    retired = service.retire_provider_session(SESSION, reason="CONTEXT_THRESHOLD")
    assert retired["status"] == "RETIRED" and retired["open_iteration"] == iteration

    state = service.inspect_run_state()
    assert state["active_provider_session"] is None
    assert state["last_retired_session"]["session_id"] == SESSION

    # A fresh session registers even though the iteration is still open.
    fresh = service.register_provider_session("session-checkpoint-0002", "codex", "gpt-test")
    assert fresh["status"] == "ACTIVE"
    # ...and the same iteration is still open, not restarted.
    with connect(run_db, readonly=True) as conn:
        assert conn.execute(
            "SELECT status FROM agent_iterations WHERE iteration_id=?", (iteration,)
        ).fetchone()[0] in ("STARTED", "GENERATING")
    assert service.get_current_handoff()["open_iteration"] == iteration


def test_checkpoint_seals_session_mutations_until_runner_retires_it(run_db, repo):
    service, iteration = _open_run(run_db, repo)
    token = "a" * 43
    with connect(run_db) as conn:
        conn.execute(
            "UPDATE agent_provider_sessions SET session_token_sha256=? WHERE session_id=?",
            (hashlib.sha256(token.encode()).hexdigest(), SESSION),
        )
    service.record_open_iteration_checkpoint(
        iteration=iteration, trigger="CONTEXT_THRESHOLD", state=_state())

    with pytest.raises(StateError, match="checkpointed"):
        service.authorize_agent_session(token)
    # The runner may repeat the checkpoint or stop the run before retirement.
    assert service.authorize_agent_session(token, allow_checkpointed=True) == SESSION


def test_latest_retired_checkpoint_session_is_deterministic_with_equal_timestamps(run_db, repo):
    service, iteration = _open_run(run_db, repo)
    token_a, token_b = "a" * 43, "b" * 43
    with connect(run_db) as conn:
        conn.execute(
            "UPDATE agent_provider_sessions SET session_token_sha256=? WHERE session_id=?",
            (hashlib.sha256(token_a.encode()).hexdigest(), SESSION),
        )
    service.record_open_iteration_checkpoint(
        iteration=iteration, trigger="CONTEXT_THRESHOLD", state=_state())
    service.retire_provider_session(SESSION, reason="CONTEXT_THRESHOLD")
    second = "session-checkpoint-0002"
    service.register_provider_session(second, "codex", "gpt-test", token_b)
    service.record_open_iteration_checkpoint(
        iteration=iteration, trigger="TURN_THRESHOLD", state=_state())
    service.retire_provider_session(second, reason="TURN_THRESHOLD")

    assert service.inspect_run_state()["last_retired_session"]["session_id"] == second
    assert service.authorize_agent_session(
        token_b, allow_latest_retired=True, allow_checkpointed=True,
    ) == second


def test_corrupt_checkpoint_blocks_fresh_session_registration(run_db, repo):
    service, iteration = _open_run(run_db, repo)
    service.record_open_iteration_checkpoint(
        iteration=iteration, trigger="CONTEXT_THRESHOLD", state=_state())
    service.retire_provider_session(SESSION, reason="CONTEXT_THRESHOLD")
    with connect(run_db) as conn:
        conn.execute(
            "UPDATE agent_session_checkpoints SET checkpoint_json='{}' WHERE iteration_id=?",
            (iteration,),
        )
    with pytest.raises(StateError, match="invalid checkpoint"):
        service.register_provider_session("session-checkpoint-0002", "codex", "gpt-test")


def test_a_retried_checkpoint_is_a_new_row_so_retry_is_detectable(run_db, repo):
    """A retry after a failed retire must not look like a missing checkpoint."""
    service, iteration = _open_run(run_db, repo)
    first = service.record_open_iteration_checkpoint(
        iteration=iteration, trigger="CONTEXT_THRESHOLD", state=_state())
    second = service.record_open_iteration_checkpoint(
        iteration=iteration, trigger="TURN_THRESHOLD", state=_state())
    assert second["checkpoint_id"] > first["checkpoint_id"]
    # The newest attempt is the one a fresh session continues from.
    assert service.get_current_handoff()["checkpoint_id"] == second["checkpoint_id"]


def test_checkpoint_tools_are_exposed_with_the_right_authority():
    assert "record_open_iteration_checkpoint" in ALLOWED_TOOLS
    assert "record_open_iteration_checkpoint" not in RUNNER_MANAGED_TOOLS
    # Retirement stays with the runner, never the model.
    assert "retire_provider_session" in RUNNER_MANAGED_TOOLS


def test_checkpoint_is_rejected_after_the_run_stops(run_db, repo):
    service, iteration = _open_run(run_db, repo)
    AgentService(run_db).stop_run("ERROR", "test backend failure")
    with pytest.raises(StateError, match="run is stopped"):
        service.record_open_iteration_checkpoint(
            iteration=iteration, trigger="CONTEXT_THRESHOLD", state=_state())


# --- immutable protocol drift ---------------------------------------------

def test_frozen_input_drift_is_terminal_and_not_ordinary_agent_feedback(run_db, repo, monkeypatch):
    """Immutable-input drift is an operator failure the agent must not investigate."""
    service = AgentService(run_db)
    monkeypatch.setattr("crem_agent.service.file_identity",
                        lambda _path: {"st_dev": 1, "st_ino": 2, "st_size": 3,
                                       "st_mtime_ns": 4, "st_ctime_ns": 5})
    with pytest.raises(ImmutableProtocolDriftError) as excinfo:
        service._verify_current_inputs()
    error = excinfo.value
    assert error.error_code == "IMMUTABLE_PROTOCOL_DRIFT"
    assert error.details["retryable"] is False
    assert error.details["incident_id"] and error.details["component"] == "crem_db"
    # Still a ConfigurationError so existing boundary handling keeps working.
    assert isinstance(error, ConfigurationError)


def test_drift_error_survives_the_rpc_envelope_with_its_incident_id(monkeypatch):
    import crem_agent.rpc as rpc

    response = {"ok": False, "error": "IMMUTABLE_PROTOCOL_DRIFT",
                "message": "frozen docking protocol differs from run initialization",
                "details": {"component": "docking_protocol", "retryable": False,
                            "incident_id": "abc123"}}

    class _Socket:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def connect(self, *a): pass
        def sendall(self, *a): pass
        def shutdown(self, *a): pass

    monkeypatch.setattr(rpc.socket, "socket", lambda *a, **k: _Socket())
    monkeypatch.setattr(rpc, "recv_message", lambda _s: response)
    with pytest.raises(ImmutableProtocolDriftError) as excinfo:
        rpc.call("/tmp/x.sock", "run-1", "dock_pending", {"iteration": 1})
    assert excinfo.value.details["incident_id"] == "abc123"
    assert excinfo.value.details["retryable"] is False


def test_live_source_edits_no_longer_invalidate_a_running_docking_batch(run_db, repo, monkeypatch):
    """Editing the checkout mid-run must not break docking; the stored fingerprint wins."""
    import inspect
    from crem_agent import service as service_module
    source = inspect.getsource(service_module.AgentService._verify_docking_protocol)
    assert "_tool_source_hash()" not in source
    assert 'stored_manifest["service"]["tool_source_sha256"]' in source


def test_codex_usage_field_names_are_understood():
    """The context trigger must not silently read zero for Codex."""
    codex = {"type": "turn.completed",
             "usage": {"input_tokens": 100, "cached_input_tokens": 90_000,
                       "cache_write_input_tokens": 400, "output_tokens": 700}}
    assert observed_context_tokens(codex) == 90_500


def test_request_cap_counts_turns_even_when_usage_is_absent(tmp_path, monkeypatch):
    """The fallback exists for missing usage, so it must not depend on usage."""
    from crem_agent.autonomous import AutonomousRunner
    prefix = _prefix(tmp_path)
    codex = tmp_path / "codex"; codex.write_text("x")
    client = tmp_path / "crem-agent"; client.write_text("x")
    monkeypatch.setattr("crem_agent.autonomous.shutil.which",
                        lambda name: str(client) if name == "crem-agent" else None)
    runner = AutonomousRunner(AutonomousConfig(
        run_id="run-1", model="gpt-test", workspace=tmp_path / "ws",
        analysis_prefix=prefix, codex_executable=codex))

    events = "".join(json.dumps(e) + "\n" for e in [
        {"type": "system", "subtype": "init", "session_id": "aaaaaaaa-bbbb-cccc-dddd"},
        {"type": "assistant", "message": {"id": "m1", "content": []}},
        {"type": "assistant", "message": {"id": "m2", "content": []}},
        {"type": "turn.completed"},
    ])
    script = tmp_path / "fake"; script.write_text("#!/bin/sh\ncat >/dev/null\nprintf '%s'" )
    monkeypatch.setattr(runner, "_archive_provider_event", lambda *a, **k: None)

    class _Proc:
        stdin = type("S", (), {"write": lambda s, d: None, "close": lambda s: None})()
        stdout = io.StringIO(events)
        def wait(self): return 0
    monkeypatch.setattr("crem_agent.autonomous.subprocess.Popen", lambda *a, **k: _Proc())
    _code, _sid, telemetry = runner._run_turn({"session_id": None, "model": "gpt-test"}, "p")
    assert telemetry["provider_requests"] == 3      # 2 assistant + 1 turn.completed
    assert telemetry["observed_context_tokens"] == 0


def test_a_completed_iteration_supersedes_its_own_checkpoint(run_db, repo):
    """A finalized iteration must never be handed back as still open."""
    with connect(run_db) as conn:
        conn.execute("UPDATE run_metadata SET session_rollover_every=1")
    service, iteration = _open_run(run_db, repo)
    service.record_open_iteration_checkpoint(
        iteration=iteration, trigger="CONTEXT_THRESHOLD", state=_state())
    assert service.get_current_handoff()["kind"] == "OPEN_ITERATION_CHECKPOINT"

    service.finish_iteration(iteration, observation="o", conclusion="c",
                             ranking_method=None, state=_state())
    handoff = service.get_current_handoff()
    assert handoff["kind"] == "ITERATION_HANDOFF"
    assert handoff["open_iteration"] is None


@pytest.mark.parametrize("value", [-1, "20", True, 1.5])
def test_checkpoint_telemetry_is_validated(run_db, repo, value):
    service, iteration = _open_run(run_db, repo)
    with pytest.raises(ConfigurationError, match="non-negative integer"):
        service.record_open_iteration_checkpoint(
            iteration=iteration, trigger="CONTEXT_THRESHOLD", state=_state(),
            observed_context_tokens=value)

@pytest.mark.parametrize("local", [False, True])
def test_retirement_uses_bounded_continuation_even_without_handoff(local):
    from crem_agent.autonomous import AutonomousRunner
    state = {"last_retired_session_id": SESSION} if local else {}
    run = {"current_handoff": {"available": False}}
    if not local:
        run["last_retired_session"] = {"session_id": SESSION}
    assert AutonomousRunner._needs_bounded_continuation(state, run)
    assert not AutonomousRunner._has_authoritative_handoff(run)
    assert not AutonomousRunner._needs_bounded_continuation({}, {})


def test_checkpoint_summary_matches_latest_valid_continuation(run_db, repo):
    service, iteration = _open_run(run_db, repo)
    service.record_open_iteration_checkpoint(iteration=iteration, trigger="CONTEXT_THRESHOLD", state=_state())
    old = service.get_current_handoff()["handoff_sha256"]
    state = _state()
    state["next_step_priorities"] = ["different next experiment"]
    service.record_open_iteration_checkpoint(iteration=iteration, trigger="TURN_THRESHOLD", state=state)
    current = service.get_current_handoff()
    assert current["handoff_sha256"] != old
    assert service.inspect_run_state()["current_handoff"]["handoff_sha256"] == current["handoff_sha256"]
    with connect(run_db) as conn:
        conn.execute("UPDATE agent_iterations SET status='ABORTED' WHERE iteration_id=?", (iteration,))
    assert service.get_current_handoff() is None
    assert not service.inspect_run_state()["current_handoff"]["available"]


def test_open_checkpoint_takes_precedence_over_completed_iteration_handoff(run_db, repo):
    service, first = _open_run(run_db, repo)
    with connect(run_db) as conn:
        conn.execute("UPDATE run_metadata SET session_rollover_every=1")
    service.finish_iteration(first, observation="done", conclusion="continue", ranking_method={}, state=_state())
    rollover = service.get_current_handoff()
    assert rollover["kind"] == "ITERATION_HANDOFF"
    with connect(run_db) as conn:
        conn.execute("""INSERT INTO agent_provider_sessions(session_id,provider,model,status,started_at)
                        VALUES ('session-checkpoint-0002','codex','gpt-test','ACTIVE',datetime('now'))""")
    second = repo.start_iteration()["iteration_id"]
    service.record_open_iteration_checkpoint(iteration=second, trigger="TURN_THRESHOLD", state=_state())
    checkpoint = service.get_current_handoff()
    inspected = service.inspect_run_state()
    assert checkpoint["kind"] == "OPEN_ITERATION_CHECKPOINT"
    assert checkpoint["open_iteration"] == second
    assert inspected["current_handoff"]["handoff_sha256"] == checkpoint["handoff_sha256"]
    assert inspected["current_session_rollover"]["handoff_sha256"] == rollover["handoff_sha256"]
    assert "handoff_json" not in inspected["current_session_rollover"]
    with connect(run_db) as conn:
        conn.execute("UPDATE agent_iterations SET status='ABORTED' WHERE iteration_id=?", (second,))
    assert service.get_current_handoff()["handoff_sha256"] == rollover["handoff_sha256"]


def test_inspection_keeps_iteration_and_handoff_on_one_read_snapshot(run_db, repo, monkeypatch):
    service, iteration = _open_run(run_db, repo)
    service.record_open_iteration_checkpoint(
        iteration=iteration, trigger="TURN_THRESHOLD", state=_state(),
    )
    digest = service.get_current_handoff()["handoff_sha256"]
    select_handoff = service._current_handoff_record

    def abort_before_handoff_selection(reader):
        # Commit from an independent connection after inspection read the iteration.
        with connect(run_db) as writer:
            writer.execute(
                "UPDATE agent_iterations SET status='ABORTED' WHERE iteration_id=?",
                (iteration,),
            )
        return select_handoff(reader)

    monkeypatch.setattr(service, "_current_handoff_record", abort_before_handoff_selection)
    inspected = service.inspect_run_state()
    assert inspected["latest_iteration"]["status"] == "STARTED"
    assert inspected["current_handoff"]["available"] is True
    assert inspected["current_handoff"]["handoff_sha256"] == digest

    monkeypatch.setattr(service, "_current_handoff_record", select_handoff)
    after = service.inspect_run_state()
    assert after["latest_iteration"]["status"] == "ABORTED"
    assert after["current_handoff"]["available"] is False
