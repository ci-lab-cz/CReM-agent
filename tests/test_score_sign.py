import pytest

from crem_agent.schema import connect
from crem_agent.service import AgentService
from conftest import add_candidate, add_seed


@pytest.mark.parametrize(
    "direction,seed_score,candidate_score,expected_optimization,expected_change",
    [
        ("minimize", -5.0, -7.0, 7.0, 2.0),
        ("maximize", 0.5, 0.8, 0.8, 0.3),
    ],
)
def test_persisted_best_scores_keep_backend_sign(
    run_db, repo, direction, seed_score, candidate_score,
    expected_optimization, expected_change,
):
    with connect(run_db) as conn:
        conn.execute(
            "UPDATE run_metadata SET docking_score_direction=?,session_rollover_every=0",
            (direction,),
        )
    add_seed(repo, score=seed_score)

    started = repo.start_iteration()
    assert started["best_score_before"] == pytest.approx(seed_score)

    mol_id = add_candidate(repo, started["iteration_id"], "CCCO")
    repo.set_docking_result(
        mol_id, {"docking_score": candidate_score, "mol_block": "pose"}
    )
    service = AgentService(run_db)
    service.finish_iteration(
        started["iteration_id"], observation="done", conclusion="done",
        ranking_method={}, state={},
    )

    with connect(run_db, readonly=True) as conn:
        iteration = conn.execute(
            "SELECT best_score_before,best_score_after FROM agent_iterations"
        ).fetchone()
        score_change = conn.execute(
            "SELECT score_change FROM agent_actions WHERE final_mol_id=?", (mol_id,)
        ).fetchone()[0]
    assert iteration["best_score_before"] == pytest.approx(seed_score)
    assert iteration["best_score_after"] == pytest.approx(candidate_score)
    assert score_change == pytest.approx(expected_change)

    summary = service.stop_run("NO_VALID_ACTIONS", "test complete")
    assert summary["best_raw_docking_score"] == pytest.approx(candidate_score)
    assert summary["best_optimization_score"] == pytest.approx(expected_optimization)
    with connect(run_db, readonly=True) as conn:
        final_best = conn.execute(
            "SELECT final_best_score FROM run_metadata WHERE id=1"
        ).fetchone()[0]
    assert final_best == pytest.approx(candidate_score)
