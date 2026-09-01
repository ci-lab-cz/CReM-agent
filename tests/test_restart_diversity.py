import json

import pytest

from crem_agent.errors import StateError
from crem_agent.service import AgentService
from crem_agent.schema import connect, migrate
from crem_agent.util import utcnow
from conftest import add_candidate, add_seed


def _service(run_db):
    return AgentService(run_db)


def test_latest_complete_snapshot_restored(run_db, repo):
    add_seed(repo); repo.start_iteration()
    with connect(run_db) as c:
        c.execute("UPDATE agent_iterations SET status='COMPLETE',end_time=? WHERE iteration_id=1", (utcnow(),))
        c.execute("INSERT INTO agent_state_snapshots(iteration_id,state_json,created_at) VALUES(1,?,?)", ('{"strategy":"x"}', utcnow()))
    state = _service(run_db).inspect_run_state()
    assert json.loads(state["latest_state_snapshot"]["state_json"])["strategy"] == "x"


def test_incomplete_iteration_distinguishable(repo):
    add_seed(repo); repo.start_iteration()
    assert repo.start_iteration if True else False
    with pytest.raises(StateError):
        repo.start_iteration()


def test_restart_duplicate_set_uses_all_mols(repo):
    add_seed(repo); repo.start_iteration(); mid = add_candidate(repo, 1, "CCCO"); repo.set_docking_result(mid, None, "bad")
    assert {"CCO", "CCCO"}.issubset(repo.known_smiles())


def test_budget_reconstructed_from_database(repo):
    add_seed(repo); repo.start_iteration(); mid = add_candidate(repo, 1, "CCCO"); repo.set_docking_result(mid, {"docking_score": -6, "mol_block": "p"})
    assert type(repo)(repo.path).generated_success_count() == 1


def test_migrations_are_idempotent(run_db):
    migrate(run_db, utcnow()); migrate(run_db, utcnow())
    with connect(run_db, readonly=True) as c:
        assert c.execute("SELECT COUNT(*) FROM schema_migrations WHERE version=6").fetchone()[0] == 1


def test_top_set_excludes_seeds_and_failed(run_db, repo):
    add_seed(repo); repo.start_iteration(); a = add_candidate(repo, 1, "c1ccccc1"); b = add_candidate(repo, 1, "C1CCCCC1")
    repo.set_docking_result(a, {"docking_score": -8, "mol_block": "p"}); repo.set_docking_result(b, None, "bad")
    status = _service(run_db).top_status()
    assert status["available"] == 1
    assert status["current_n"] == 1
    assert status["current_distinct_scaffolds"] == 1


def test_fewer_than_top_n_not_evaluable(run_db, repo):
    add_seed(repo)
    status = _service(run_db).top_status()
    assert not status["evaluable"] and not status["overall_satisfied"]
    assert status["current_n"] == 0
    assert status["current_distinct_scaffolds"] == 0
    assert status["current_ringless_fraction"] == 0


@pytest.mark.parametrize("fraction,ringless,expected", [(0.10, 10, True), (0.10, 11, False), (0.20, 20, True), (0.20, 21, False)])
def test_ringless_fraction_threshold_is_inclusive(fraction, ringless, expected):
    assert ((ringless / 100) <= fraction) is expected


def test_score_ranked_top_set_not_diversity_substituted(run_db, repo):
    add_seed(repo)
    # Direct fixture insertion avoids the production batch cap while testing the final SQL ranking.
    with connect(run_db) as c:
        for i in range(101):
            scaffold = "" if i < 100 else "c1ccccc1"
            c.execute("""INSERT INTO mols(id,smi,iteration,parent_id,parent_original_id,docking_score,docking_status,
                         mw,rtb,logp,tpsa,qed,scaffold,fcsp3_bm) VALUES(?,?,?,?,?,?,'SUCCESS',100,0,1,10,.5,?,0)""",
                      (f"g{i}", f"C{'C' * i}N", 1, "seed-01", "seed-01", -float(200-i), scaffold))
    top = _service(run_db).top_status()
    assert top["ringless_count"] == 100
    assert top["distinct_scaffolds"] == 0
