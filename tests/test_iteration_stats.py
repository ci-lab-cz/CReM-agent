import pytest

from crem_agent.errors import ConfigurationError, StateError
from crem_agent.schema import connect
from crem_agent.service import AgentService
from crem_agent.tool_api import validate_tool_params
from conftest import add_seed


def _generated_result(product="CCN", *, returned=1, offset=0, truncated=False):
    return {
        "products": [{"product_smiles": product}],
        "offset": offset,
        "limit": 10,
        "returned": returned,
        "truncated": truncated,
        "next_offset": offset + returned if truncated else None,
    }


def test_generation_events_are_idempotent_and_counters_are_derived(run_db, repo, monkeypatch):
    add_seed(repo)
    repo.start_iteration()
    service = AgentService(run_db)
    monkeypatch.setattr(service.crem, "apply", lambda **kwargs: _generated_result())
    parameters = {
        "operation": "grow", "smiles": "CCO", "radius": 3,
        "fragment_row_id": 1, "event_key": "attempt-1",
    }

    first = service.apply_crem_operation(**parameters)
    resumed = AgentService(run_db)
    monkeypatch.setattr(resumed.crem, "apply", lambda **kwargs: _generated_result())
    repeated = resumed.apply_crem_operation(**parameters)
    second_attempt = service.apply_crem_operation(**{**parameters, "event_key": "attempt-2"})

    assert first["generation_event"]["iteration"] == 1
    assert first["generation_event"]["status"] == "recorded"
    assert repeated["generation_event"]["status"] == "reused"
    assert second_attempt["generation_event"]["status"] == "recorded"
    with connect(run_db, readonly=True) as conn:
        row = conn.execute("SELECT * FROM agent_iterations WHERE iteration_id=1").fetchone()
        events = conn.execute("SELECT COUNT(*) FROM agent_generation_events").fetchone()[0]
    assert events == 2
    assert (row["number_generated_candidates"], row["number_chemically_valid"],
            row["number_transformation_steps"]) == (2, 2, 0)


def test_progress_status_derives_compact_authoritative_counts(run_db, repo, monkeypatch):
    add_seed(repo, score=-5.25)
    repo.start_iteration()
    service = AgentService(run_db)
    monkeypatch.setattr(service.crem, "apply", lambda **kwargs: _generated_result(returned=2))
    service.apply_crem_operation(
        operation="grow", smiles="CCO", radius=3, fragment_row_id=1,
        event_key="progress-attempt",
    )
    monkeypatch.setattr(
        service.crem, "apply_path",
        lambda *_args, **_kwargs: [{"product_smiles": "CCN", "enumerated_products": 3}],
    )
    service.apply_path(
        [{"operation": "grow"}], primary_parent_id="seed-01",
        event_key="candidate-path",
    )

    status = service.progress_status()

    assert status == {
        "iteration": 1,
        "iteration_status": "STARTED",
        "generation_requests_recorded": 2,
        "crem_products_returned": 5,
        "exploratory_products_returned": 2,
        "path_step_products_returned": 3,
        "candidate_tokens_created": 1,
        "candidate_tokens_expired": 0,
        "unique_candidates_submitted": 0,
        "pending_candidate_dockings": 0,
        "successful_candidate_dockings": 0,
        "failed_candidate_dockings": 0,
        "not_docked_candidates": 0,
        "seed_molecules": 1,
        "required_seeds": 10,
        "missing_seeds": 9,
        "successfully_docked_seeds": 1,
        "best_raw_docking_score": -5.25,
        "score_direction": "minimize",
        "remaining_budget": 3,
        "maximum_budget": 3,
        "stopped": False,
    }

    inspected = service.inspect_run_state()["generation_metrics"]
    assert inspected == {
        "generation_requests_recorded": 2,
        "crem_products_returned": 5,
        "exploratory_products_returned": 2,
        "path_step_products_returned": 3,
        "candidate_tokens_created": 1,
        "candidate_tokens_expired": 0,
        "unique_candidates_submitted": 0,
        "pending_candidate_dockings": 0,
        "successful_candidate_dockings": 0,
        "failed_candidate_dockings": 0,
        "not_docked_candidates": 0,
    }
    assert service.summary()["generation_metrics"] == inspected


def test_inspect_run_state_exposes_authoritative_seed_requirements(run_db, repo):
    service = AgentService(run_db)
    initial = service.inspect_run_state()
    assert (initial["seeds"], initial["required_seeds"], initial["missing_seeds"]) == (0, 10, 10)
    assert initial["latest_state_snapshot"] == {
        "available": False, "snapshot_id": None, "iteration_id": None,
        "created_at": None, "state_sha256": None,
    }
    assert initial["current_handoff"] == {
        "available": False, "completed_iteration": None, "handoff_sha256": None,
    }

    add_seed(repo)
    updated = service.inspect_run_state()
    assert (updated["seeds"], updated["required_seeds"], updated["missing_seeds"]) == (1, 10, 9)


def test_generation_event_key_cannot_be_reused_for_another_request(run_db, repo, monkeypatch):
    add_seed(repo)
    repo.start_iteration()
    service = AgentService(run_db)
    monkeypatch.setattr(service.crem, "apply", lambda **kwargs: _generated_result())
    common = {"operation": "grow", "smiles": "CCO", "radius": 3,
              "fragment_row_id": 1, "event_key": "one-action"}
    service.apply_crem_operation(**common)

    with pytest.raises(StateError, match="different request"):
        service.apply_crem_operation(**{**common, "smiles": "CCN"})


def test_generation_requires_open_iteration_or_explicit_posthoc(run_db, monkeypatch):
    service = AgentService(run_db)
    monkeypatch.setattr(service.crem, "apply", lambda **kwargs: _generated_result())
    parameters = {"operation": "grow", "smiles": "CCO", "radius": 3,
                  "fragment_row_id": 1, "event_key": "posthoc"}
    with pytest.raises(StateError, match="open iteration"):
        service.apply_crem_operation(**parameters)

    result = service.apply_crem_operation(**parameters, scope="POSTHOC")
    assert result["generation_event"]["scope"] == "POSTHOC"
    assert result["generation_event"]["iteration"] is None


def test_posthoc_scope_cannot_bypass_open_iteration_statistics(run_db, repo, monkeypatch):
    add_seed(repo)
    repo.start_iteration()
    service = AgentService(run_db)
    monkeypatch.setattr(service.crem, "apply", lambda **kwargs: _generated_result())
    with pytest.raises(StateError, match="while an iteration is open"):
        service.apply_crem_operation(
            operation="grow", smiles="CCO", radius=3, fragment_row_id=1,
            event_key="bypass", scope="POSTHOC",
        )


def test_production_generation_requires_event_key():
    parameters = {"operation": "grow", "smiles": "CCO", "radius": 3, "fragment_row_id": 1}
    with pytest.raises(ConfigurationError, match="requires event_key"):
        validate_tool_params("apply_crem_operation", parameters, isolated=True)
    validate_tool_params("apply_crem_operation", {**parameters, "event_key": "attempt"}, isolated=True)


def test_direct_service_generation_may_create_event_key(run_db, repo, monkeypatch):
    add_seed(repo)
    repo.start_iteration()
    service = AgentService(run_db)
    monkeypatch.setattr(service.crem, "apply", lambda **kwargs: _generated_result())
    result = service.apply_crem_operation(
        operation="grow", smiles="CCO", radius=3, fragment_row_id=1,
    )
    assert result["generation_event"]["event_key"]


def test_inspection_and_finish_reconcile_generation_cache(run_db, repo, monkeypatch):
    add_seed(repo)
    repo.start_iteration()
    service = AgentService(run_db)
    monkeypatch.setattr(service.crem, "apply", lambda **kwargs: _generated_result())
    service.apply_crem_operation(
        operation="grow", smiles="CCO", radius=3, fragment_row_id=1, event_key="one",
    )
    with connect(run_db) as conn:
        conn.execute(
            """UPDATE agent_iterations SET number_generated_candidates=99,
                      number_chemically_valid=98,number_transformation_steps=97
               WHERE iteration_id=1"""
        )

    inspected = service.inspect_run_state()["latest_iteration"]
    assert (inspected["number_generated_candidates"], inspected["number_chemically_valid"],
            inspected["number_transformation_steps"]) == (1, 1, 0)
    service.finish_iteration(1, observation="done", conclusion="done", ranking_method={}, state={})
    with connect(run_db, readonly=True) as conn:
        row = conn.execute(
            """SELECT number_generated_candidates,number_chemically_valid,
                      number_transformation_steps FROM agent_iterations WHERE iteration_id=1"""
        ).fetchone()
    assert tuple(row) == (1, 1, 0)


def test_finish_expires_ready_tokens_without_rejecting_or_blacklisting_molecule(
    run_db, repo, monkeypatch,
):
    add_seed(repo)
    repo.start_iteration()
    service = AgentService(run_db)
    monkeypatch.setattr(
        service.crem, "apply_path",
        lambda *_args, **_kwargs: [{"product_smiles": "CCN", "enumerated_products": 1}],
    )
    first = service.apply_path(
        [{"operation": "grow"}], primary_parent_id="seed-01", event_key="first-path",
    )

    finished = service.finish_iteration(
        1, observation="not selected", conclusion="continue", ranking_method={}, state={},
    )

    with connect(run_db, readonly=True) as conn:
        token = conn.execute(
            "SELECT status,expired_at,rejected_at,rejection_id FROM agent_candidate_tokens WHERE token=?",
            (first["candidate_token"],),
        ).fetchone()
        rejection_count = conn.execute("SELECT COUNT(*) FROM agent_rejections").fetchone()[0]
    assert token[0] == "EXPIRED" and token[1] is not None
    assert token[2] is None and token[3] is None and rejection_count == 0
    assert finished["generation_metrics"]["candidate_tokens_expired"] == 1

    repo.start_iteration()
    second = service.apply_path(
        [{"operation": "grow"}], primary_parent_id="seed-01", event_key="second-path",
    )
    assert second["candidate_smiles"] == first["candidate_smiles"]
    assert second["candidate_token"] != first["candidate_token"]
    assert second["status"] == "ready"


def test_record_rejection_is_idempotent_and_authoritative(run_db, repo):
    add_seed(repo); repo.start_iteration()
    first = repo.record_rejection(1, "DUPLICATE", {}, smiles="CCC", event_key="attempt-1")
    repeated = repo.record_rejection(1, "DUPLICATE", {}, smiles="CCC", event_key="attempt-1")
    repo.record_rejection(1, "PHYSICOCHEM_FILTER", {}, smiles="CCCC", event_key="attempt-2")
    with connect(run_db, readonly=True) as conn:
        row = conn.execute("SELECT duplicate_count,number_physchem_failed FROM agent_iterations WHERE iteration_id=1").fetchone()
        events = conn.execute("SELECT COUNT(*) FROM agent_rejections").fetchone()[0]
    assert first == repeated
    assert tuple(row) == (1, 1)
    assert events == 2
