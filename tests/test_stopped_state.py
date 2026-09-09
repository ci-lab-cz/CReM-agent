import json

import pytest

from crem_agent.chemistry import properties
from crem_agent.errors import StateError
from crem_agent.schema import connect
from crem_agent.service import AgentService
from crem_agent.tool_api import dispatch_tool
from conftest import add_seed


def _open_iteration(repo):
    add_seed(repo)
    return repo.start_iteration()["iteration_id"]


def _allow_agent_early_stop(run_db):
    with connect(run_db) as conn:
        value = json.loads(conn.execute(
            "SELECT config_json FROM run_metadata WHERE id=1"
        ).fetchone()[0])
        value["allow_agent_early_stop"] = True
        conn.execute(
            "UPDATE run_metadata SET config_json=? WHERE id=1",
            (json.dumps(value, sort_keys=True),),
        )


def test_agent_stop_is_rejected_while_target_remains_by_default(run_db, repo):
    iteration = _open_iteration(repo)
    service = AgentService(run_db)

    with pytest.raises(StateError, match="AGENT_STOP is disabled"):
        service.stop_run("AGENT_STOP", "diminishing returns")

    with connect(run_db, readonly=True) as conn:
        assert conn.execute(
            "SELECT final_stop_reason FROM run_metadata WHERE id=1"
        ).fetchone()[0] is None
        assert conn.execute(
            "SELECT status FROM agent_iterations WHERE iteration_id=?", (iteration,)
        ).fetchone()[0] == "STARTED"


@pytest.mark.parametrize("reason", ["NO_VALID_ACTIONS", "AGENT_STOP", "ERROR", "BUDGET_EXHAUSTED"])
def test_every_stop_reason_makes_repository_mutation_terminal(run_db, repo, reason):
    iteration = _open_iteration(repo)
    if reason == "AGENT_STOP":
        _allow_agent_early_stop(run_db)
    if reason == "BUDGET_EXHAUSTED":
        with connect(run_db) as conn:
            conn.execute("UPDATE run_metadata SET max_successful_dockings=0 WHERE id=1")
    service = AgentService(run_db)
    service.stop_run(reason, "terminal test")
    with pytest.raises(StateError, match="run is stopped"):
        repo.record_rejection(iteration, "OTHER", {})


def test_stop_aborts_open_iteration_and_is_idempotent_only_for_same_record(run_db, repo):
    iteration = _open_iteration(repo)
    _allow_agent_early_stop(run_db)
    service = AgentService(run_db)
    first = service.stop_run("AGENT_STOP", "operator requested stop")
    with connect(run_db, readonly=True) as conn:
        row = conn.execute("SELECT status,end_time,iteration_conclusion FROM agent_iterations").fetchone()
        run_end = conn.execute("SELECT run_end FROM run_metadata WHERE id=1").fetchone()[0]
    assert row["status"] == "ABORTED"
    assert row["end_time"] == run_end
    assert row["iteration_conclusion"] == "Run stopped: AGENT_STOP — operator requested stop"
    assert first["aborted_iterations"] == 1

    repeated = service.stop_run("AGENT_STOP", "operator requested stop")
    assert repeated["already_stopped"] is True
    with connect(run_db, readonly=True) as conn:
        assert conn.execute("SELECT run_end FROM run_metadata WHERE id=1").fetchone()[0] == run_end
    with pytest.raises(StateError, match="terminal history cannot be rewritten"):
        service.stop_run("ERROR", "different terminal record")
    with pytest.raises(StateError, match="terminal history cannot be rewritten"):
        service.stop_run("AGENT_STOP", "different detail")
    assert iteration == 1


@pytest.mark.parametrize("requested_reason", ["ERROR", "BUDGET_EXHAUSTED"])
def test_exhausted_budget_preserves_explicit_stop_reason(run_db, repo, requested_reason):
    """An unrecoverable failure keeps ERROR and its detail even at remaining == 0."""
    with connect(run_db) as conn:
        conn.execute("UPDATE run_metadata SET max_successful_dockings=0 WHERE id=1")
    service = AgentService(run_db)

    stopped = service.stop_run(requested_reason, "backend incident 9f3c1a")
    assert stopped["stop_reason"] == requested_reason
    # Budget exhaustion is recorded as separate state, so ERROR never hides it.
    assert stopped["budget_exhausted"] is True
    with connect(run_db, readonly=True) as conn:
        stored_reason, diversity = conn.execute(
            "SELECT final_stop_reason,final_diversity_json FROM run_metadata WHERE id=1"
        ).fetchone()
    assert stored_reason == requested_reason
    stored = json.loads(diversity)
    assert stored["budget_exhausted"] is True and stored["remaining_budget"] == 0
    assert stored["detail"] == "backend incident 9f3c1a"

    repeated = service.stop_run(requested_reason, "backend incident 9f3c1a")
    assert repeated["stop_reason"] == requested_reason
    assert repeated["already_stopped"] is True
    assert repeated["budget_exhausted"] is True


@pytest.mark.parametrize("requested_reason", ["AGENT_STOP", "NO_VALID_ACTIONS"])
def test_exhausted_budget_rejects_non_terminal_stop_reasons(run_db, repo, requested_reason):
    """An exhausted budget is BUDGET_EXHAUSTED unless an unrecoverable failure ended it."""
    with connect(run_db) as conn:
        conn.execute("UPDATE run_metadata SET max_successful_dockings=0 WHERE id=1")
    service = AgentService(run_db)

    with pytest.raises(StateError, match="budget is exhausted"):
        service.stop_run(requested_reason, "model selected the wrong terminal reason")
    with connect(run_db, readonly=True) as conn:
        assert conn.execute(
            "SELECT final_stop_reason FROM run_metadata WHERE id=1"
        ).fetchone()[0] is None


def test_all_search_mutation_boundaries_reject_after_stop(run_db, repo, tmp_path):
    iteration = _open_iteration(repo)
    _allow_agent_early_stop(run_db)
    hypothesis_id = repo.record_hypothesis(iteration, "h", "e", {})
    service = AgentService(run_db)
    service.stop_run("AGENT_STOP", "freeze")
    seed_file = tmp_path / "seed.smi"
    seed_file.write_text("CCO\n")

    mutations = [
        lambda: repo.insert_seed(mol_id="seed-02", smiles="CCN", props=properties("CCN"), rank=2,
                                 provenance="USER_INPUT", rationale="late", metrics={}),
        lambda: repo.start_iteration(),
        lambda: repo.set_iteration_status(iteration, "FAILED"),
        lambda: repo.record_hypothesis(iteration, "late", "late", {}),
        lambda: repo.conclude_hypothesis(hypothesis_id, "ABANDONED", "late"),
        lambda: repo.record_rejection(iteration, "OTHER", {}),
        lambda: repo.set_docking_result("seed-01", {"docking_score": -1}),
        lambda: service.add_user_seeds(seed_file),
        lambda: service.select_crem_seeds([]),
        lambda: service.start_iteration(),
        lambda: service.apply_path([]),
        lambda: service.submit_for_docking(iteration=iteration, hypothesis_id=None,
                                           candidate_token="x", rationale="late", expected_effect="late"),
        lambda: service.dock_seeds(fake=True),
        lambda: service.dock_pending(iteration, fake=True),
        lambda: service.record_shortlist(iteration, []),
        lambda: service.record_service_environment_snapshot("late"),
        lambda: service.record_analysis_environment(rationale="late", packages=[], provenance={}),
        lambda: service.finish_iteration(iteration, observation="late", conclusion="late",
                                         ranking_method={}, state={}),
    ]
    for mutate in mutations:
        with pytest.raises(StateError, match="run is stopped"):
            mutate()


def test_posthoc_analysis_is_allowed_and_cannot_change_final_summary(run_db, repo):
    _open_iteration(repo)
    _allow_agent_early_stop(run_db)
    stale_service_instance = AgentService(run_db)
    service = AgentService(run_db)
    service.stop_run("AGENT_STOP", "analysis follows")
    with connect(run_db, readonly=True) as conn:
        before = dict(conn.execute(
            "SELECT run_end,final_stop_reason,final_success_count,final_best_score,final_diversity_json "
            "FROM run_metadata WHERE id=1"
        ).fetchone())

    result = service.record_custom_analysis(
        analysis_type="POSTHOC_CLUSTERING", parameters={}, result={"clusters": 1},
        provenance={"packages": []}, iteration=1,
    )
    assert result["analysis_scope"] == "POSTHOC"
    with connect(run_db, readonly=True) as conn:
        row = conn.execute("SELECT analysis_scope,evidence_class FROM agent_analyses").fetchone()
        after = dict(conn.execute(
            "SELECT run_end,final_stop_reason,final_success_count,final_best_score,final_diversity_json "
            "FROM run_metadata WHERE id=1"
        ).fetchone())
    assert tuple(row) == ("POSTHOC", "AGENT_GENERATED")
    assert after == before
    assert service.inspect_run_state()["stopped"] is True
    assert stale_service_instance.inspect_run_state()["stopped"] is True
    assert service.summary()["aborted_iterations"] == 1

    dispatched = dispatch_tool(service, "record_custom_analysis", {
        "analysis_type": "POSTHOC_DISPATCH", "parameters": {}, "result": {"clusters": 1},
        "provenance": {"packages": []}, "iteration": 1,
    }, isolated=True)
    assert dispatched["analysis_scope"] == "POSTHOC"
    repeated_stop = dispatch_tool(
        service, "stop_run", {"reason": "AGENT_STOP", "detail": "analysis follows"},
        isolated=True,
    )
    assert repeated_stop["already_stopped"] is True


def test_mutating_cli_tools_fail_at_dispatch_boundary_after_stop(run_db, repo):
    iteration = _open_iteration(repo)
    _allow_agent_early_stop(run_db)
    hypothesis_id = repo.record_hypothesis(iteration, "h", "e", {})
    service = AgentService(run_db)
    service.stop_run("AGENT_STOP", "CLI freeze")
    calls = {
        "select_crem_seeds": {"selections": []},
        "apply_crem_operation": {
            "operation": "grow", "smiles": "CCO", "radius": 3,
            "fragment_row_id": 1, "iteration": iteration,
        },
        "apply_multistep_path": {"steps": []},
        "filter_candidates": {"smiles": ["CCO"], "iteration": iteration},
        "deduplicate_candidates": {"smiles": ["CCO"], "iteration": iteration},
        "start_iteration": {},
        "record_hypothesis": {
            "iteration": iteration, "hypothesis": "late", "expected": "late", "references": {},
        },
        "conclude_hypothesis": {
            "hypothesis_id": hypothesis_id, "status": "ABANDONED", "conclusion": "late",
        },
        "record_rejection": {"iteration": iteration, "reason": "OTHER", "details": {}},
        "record_shortlist": {"iteration": iteration, "candidates": []},
        "record_environment_snapshot": {"rationale": "late"},
        "record_service_environment_snapshot": {"rationale": "late"},
        "record_analysis_environment": {"rationale": "late", "packages": [], "provenance": {}},
        "submit_for_docking": {
            "iteration": iteration, "hypothesis_id": None, "candidate_token": "x",
            "rationale": "late", "expected_effect": "late",
        },
        "dock_pending": {"iteration": iteration},
        "dock_seeds": {},
        "finish_iteration": {
            "iteration": iteration, "observation": "late", "conclusion": "late",
            "ranking_method": {}, "state": {},
        },
        "record_agent_state": {
            "iteration": iteration, "observation": "late", "conclusion": "late",
            "ranking_method": {}, "state": {},
        },
    }
    for tool, params in calls.items():
        with pytest.raises(StateError, match="run is stopped"):
            dispatch_tool(service, tool, params)


def test_stop_records_undocked_molecules_as_not_docked_not_failed(run_db, repo):
    """A molecule the backend never evaluated is neither a failure nor a success."""
    from conftest import add_candidate

    add_seed(repo, "seed-01", "CCO", -5.0)
    repo.start_iteration("observation")
    failed_id = add_candidate(repo, 1, "CCCO")
    undocked_id = add_candidate(repo, 1, "CCCCO")
    repo.set_docking_result(failed_id, None, "ligand preparation failed")
    _allow_agent_early_stop(run_db)
    service = AgentService(run_db)

    service.stop_run("AGENT_STOP", "operator ended the pilot")

    with connect(run_db, readonly=True) as conn:
        statuses = dict(conn.execute(
            "SELECT id,docking_status FROM mols WHERE parent_id IS NOT NULL"
        ))
        error = conn.execute(
            "SELECT docking_error FROM mols WHERE id=?", (undocked_id,)
        ).fetchone()[0]
        outcome = conn.execute(
            "SELECT docking_outcome FROM agent_actions WHERE final_mol_id=?", (undocked_id,)
        ).fetchone()[0]
    assert statuses == {failed_id: "FAILED", undocked_id: "NOT_DOCKED"}
    assert "never" in error or "before this molecule was docked" in error
    assert outcome == "NOT_DOCKED"

    summary = service.summary()
    assert summary["generated_docking_failures"] == 1
    assert summary["generated_molecules_not_docked"] == 1
    assert summary["successfully_docked_generated_molecules"] == 0
    # Every submitted molecule is accounted for by exactly one terminal state.
    assert summary["generated_molecules_submitted"] == (
        summary["generated_docking_failures"]
        + summary["generated_molecules_not_docked"]
        + summary["successfully_docked_generated_molecules"]
    )
    assert summary["generation_metrics"]["pending_candidate_dockings"] == 0


def test_not_docked_molecules_are_terminal_and_never_regenerated(run_db, repo):
    from conftest import add_candidate

    add_seed(repo, "seed-01", "CCO", -5.0)
    repo.start_iteration("observation")
    undocked_id = add_candidate(repo, 1, "CCCO")
    _allow_agent_early_stop(run_db)
    AgentService(run_db).stop_run("AGENT_STOP", "operator ended the pilot")

    # Terminal: the stopped run rejects any further docking result for the row, and
    # it never returns to the docking queue.
    with pytest.raises(StateError, match="run is stopped"):
        repo.set_docking_result(undocked_id, {"docking_score": -7.0})
    assert repo.pending() == []
    # Still a known molecule, so duplicate prevention keeps holding.
    assert "CCCO" in repo.known_smiles()
    # It never counted toward the successful-docking budget.
    assert repo.generated_success_count() == 0
