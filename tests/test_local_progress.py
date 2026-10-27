import copy
import json

import pytest

from crem_agent.errors import StateError
from crem_agent.local_progress import (
    ACTION_WINDOW,
    MAX_REMINDERS,
    PROGRESS_REMINDER_TEXT,
    advance_progress,
    initialize_progress,
)


def run_state():
    return {
        "seeds": 3,
        "successfully_docked_seeds": 3,
        "generation_metrics": {
            "crem_products_returned": 0,
            "candidate_tokens_created": 0,
            "unique_candidates_submitted": 0,
            "pending_candidate_dockings": 0,
            "successful_candidate_dockings": 0,
            "failed_candidate_dockings": 0,
            "not_docked_candidates": 0,
        },
        "run_status": "ACTIVE",
    }


def test_windows_restart_and_bounded_reminders_without_stopping():
    run = run_state()
    state = initialize_progress(run)
    assert state["actions_without_progress"] == 0
    assert ACTION_WINDOW == 8 and MAX_REMINDERS == 2
    for action in range(1, 35):
        state = initialize_progress(run, json.loads(json.dumps(state)))
        before = copy.deepcopy(state)
        state, decision = advance_progress(state, run)
        assert before["actions_without_progress"] == action - 1
        assert state["actions_without_progress"] == action
        expected = "remind" if action in (8, 16) else None
        assert decision == expected
        assert state["reminders_issued"] == min(action // 8, 2)


@pytest.mark.parametrize("field", list(run_state()["generation_metrics"]) + [
    "seeds", "successfully_docked_seeds"
])
def test_each_scientific_milestone_resets_allowance(field):
    run = run_state()
    state = initialize_progress(run)
    for _ in range(24):
        state, _ = advance_progress(state, run)
    target = run if field in ("seeds", "successfully_docked_seeds") else run["generation_metrics"]
    target[field] += 1
    reset, decision = advance_progress(state, run)
    assert decision is None
    assert reset["actions_without_progress"] == reset["reminders_issued"] == 0
    assert initialize_progress(run, state) == reset
    reset, _ = advance_progress(reset, run)
    assert reset["actions_without_progress"] == 1


def test_bookkeeping_and_empty_generation_requests_do_not_reset():
    run = run_state()
    state = initialize_progress(run)
    for index in range(24):
        run.update({
            "latest_iteration": index,
            "hypotheses": index,
            "reads": index,
            "latest_state_snapshot": index,
            "agent_provider_session": str(index),
        })
        run["generation_metrics"].update({
            "generation_requests_recorded": index,
            "candidate_tokens_expired": index,
        })
        state, decision = advance_progress(state, run)
    assert decision is None
    assert state["actions_without_progress"] == 24
    assert state["reminders_issued"] == 2


@pytest.mark.parametrize("terminal", [{"stopped": True}, {"run_status": "STOPPED"}])
def test_terminal_run_does_not_emit_or_count(terminal):
    run = run_state()
    state = initialize_progress(run)
    for _ in range(7):
        state, _ = advance_progress(state, run)
    before = copy.deepcopy(state)
    run.update(terminal)
    state, decision = advance_progress(state, run)
    assert decision is None and state == before


@pytest.mark.parametrize("mutation", [
    lambda s: s.pop("fingerprint"),
    lambda s: s.update(actions_without_progress=-1),
    lambda s: s.update(actions_without_progress=True),
    lambda s: s.update(actions_without_progress=8),
    lambda s: s.update(reminders_issued=3),
    lambda s: s["fingerprint"].update(seeds="3"),
    lambda s: s["fingerprint"].pop("seeds"),
    lambda s: s.update(extra=1),
])
def test_malformed_persistence_fails_even_after_milestone_change(mutation):
    run = run_state()
    state = initialize_progress(run)
    mutation(state)
    run["seeds"] += 1
    with pytest.raises(StateError):
        initialize_progress(run, state)
    with pytest.raises(StateError):
        advance_progress(state, run)


@pytest.mark.parametrize("persisted", [[], False, 0, "invalid"])
def test_non_object_persistence_rejected(persisted):
    with pytest.raises(StateError):
        initialize_progress(run_state(), persisted)


def test_missing_metrics_default_to_zero_without_aliasing():
    state = initialize_progress({})
    resumed = initialize_progress({}, state)
    resumed["fingerprint"]["seeds"] = 9
    assert state["fingerprint"]["seeds"] == 0


@pytest.mark.parametrize("run", [
    None, {"generation_metrics": None}, {"seeds": True},
    {"successfully_docked_seeds": -1},
    {"generation_metrics": {"candidate_tokens_created": 1.5}},
])
def test_invalid_authoritative_counters_rejected(run):
    with pytest.raises(StateError):
        initialize_progress(run)


def test_transitions_do_not_mutate_inputs():
    run = run_state()
    state = initialize_progress(run)
    before_run, before_state = copy.deepcopy(run), copy.deepcopy(state)
    advance_progress(state, run)
    assert run == before_run and state == before_state


def test_reminder_preserves_scientific_choice_and_ready_proofs():
    assert "evidence is still missing" in PROGRESS_REMINDER_TEXT
    assert "justified next action" in PROGRESS_REMINDER_TEXT
    assert "analysis will change" in PROGRESS_REMINDER_TEXT
    assert "READY" in PROGRESS_REMINDER_TEXT
