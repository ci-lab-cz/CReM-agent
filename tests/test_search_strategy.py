import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from crem_agent.config import RunConfig
from crem_agent.errors import ConfigurationError, InvalidArgumentsError, StateError
from crem_agent.repository import RunRepository
from crem_agent.schema import connect, create_search_phase_table, migrate
from crem_agent.search_strategy import normalize_search_strategy, scheduled_boundary
from crem_agent.util import utcnow


@pytest.fixture
def setup_run(tmp_path):
    def setup(settings=None, maximum=5):
        path = tmp_path / "run.sqlite"
        migrate(path, utcnow())
        config = {"search_strategy": settings} if settings is not None else {}
        with connect(path) as conn:
            conn.execute(
                """INSERT INTO run_metadata (
                    id,run_start,tool_git_commit,crem_git_commit,crem_version,crem_db_path,
                    crem_db_schema,crem_set,docking_backend,agent_environment_json,
                    dependency_versions_json,random_seed,property_limits_json,radius_min,
                    radius_max,n_seeds,max_successful_dockings,max_dock_batch,top_n,
                    min_top_scaffolds,max_ringless_fraction,store_shortlist,ncpu,config_json
                ) VALUES (1,?,'tool','crem','version','fragments.sqlite',2,'set','qvina',
                    '{}','{}',0,'{}',3,5,1,?,3,100,50,0.1,50,1,?)""",
                (utcnow(), maximum, json.dumps(config)),
            )
            if settings and settings["mode"] != "original":
                create_search_phase_table(conn)
        return RunRepository(path)
    return setup


@pytest.mark.parametrize(("fraction", "boundary"), [(0, 0), (0.2, 1), (0.5, 2), (0.8, 4), (0.9, 4), (1, 5)])
def test_scheduled_floor_for_fractional_boundaries(fraction, boundary):
    strategy = normalize_search_strategy({"mode": "scheduled", "exploration_fraction": fraction})
    assert scheduled_boundary(strategy, 5) == boundary


@pytest.mark.parametrize("value", [
    False, [], "auto", {"mode": []}, {"mode": "unknown"}, {"bogus": True},
    {"mode": "scheduled"}, {"mode": "scheduled", "exploration_fraction": False},
    {"mode": "scheduled", "exploration_fraction": float("nan")},
    {"mode": "scheduled", "exploration_fraction": float("inf")},
    {"mode": "scheduled", "exploration_fraction": -0.01},
    {"mode": "scheduled", "exploration_fraction": 1.01},
    {"mode": "scheduled", "exploration_fraction": "0.8"},
    {"mode": "auto", "exploration_fraction": 0.8}, {"exploration_fraction": None},
    {"transformation_potential": 1},
])
def test_strategy_rejects_invalid_or_ambiguous_config(value):
    with pytest.raises(ConfigurationError):
        normalize_search_strategy(value)


def test_original_default_serialization_and_ablation(tmp_path, setup_run):
    config = RunConfig(tmp_path / "output", tmp_path / "crem.db")
    assert "search_strategy" not in config.serializable()
    assert config.effective_search_strategy == {"mode": "original", "transformation_potential": False}
    enabled = RunConfig(config.output_db, config.crem_db, search_strategy={"transformation_potential": True})
    assert enabled.serializable()["search_strategy"] == {"mode": "original", "transformation_potential": True}
    repo = setup_run(enabled.effective_search_strategy)
    with pytest.raises(InvalidArgumentsError, match="only to auto or scheduled"):
        repo.start_iteration(phase_decision={"phase": "EXPLORATION", "reason": "test"})
    assert "phase_decision" not in repo.start_iteration()
    assert repo.search_phase_status() is None
    with connect(repo.path, readonly=True) as conn:
        assert not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='agent_iteration_phase_decisions'"
        ).fetchone()


def test_auto_agent_can_start_in_either_phase_and_change_both_directions(setup_run):
    repo = setup_run({"mode": "auto"})
    with pytest.raises(InvalidArgumentsError, match="phase_decision"):
        repo.start_iteration()
    with pytest.raises(InvalidArgumentsError, match="requires phase"):
        repo.start_iteration(phase_decision={"reason": "phase unspecified"})
    assert repo.search_phase_status()["recommended_next_phase"] is None
    for iteration, phase in enumerate(("EXPLOITATION", "EXPLORATION", "EXPLOITATION"), 1):
        decision = {"phase": phase, "reason": "New evidence", "evidence": [{"query_id": "observation-id"}]}
        started = repo.start_iteration(phase_decision=decision)
        assert started["phase_decision"]["changed"] is (iteration > 1)
        assert started["phase_decision"]["evidence"] == decision["evidence"]
        reopened = RunRepository(repo.path)
        assert reopened.search_phase_status()["active_phase"] == phase
        assert reopened.search_phase_status()["recommended_next_phase"] is None
        assert reopened.iteration_phase_decision(iteration) == started["phase_decision"]
        with pytest.raises(StateError, match="incomplete iteration"):
            reopened.start_iteration(phase_decision=decision)
        repo.set_iteration_status(iteration, "COMPLETE")
        assert reopened.search_phase_status()["active_phase"] is None


def test_scheduled_crossing_keeps_realized_evaluations_in_producing_phase(setup_run):
    repo = setup_run({"mode": "scheduled", "exploration_fraction": 0.4})
    with connect(repo.path) as conn:
        conn.execute("INSERT INTO mols(id,smi,docking_status,docking_score) VALUES('seed','C','SUCCESS',-5)")
    with pytest.raises(InvalidArgumentsError, match="conflicts"):
        repo.start_iteration(phase_decision={"phase": "EXPLOITATION", "reason": "wrong phase"})
    initial = repo.start_iteration(phase_decision={"reason": "Start the scheduled investigation"})
    assert initial["phase_decision"]["phase"] == "EXPLORATION"
    assert initial["phase_decision"]["success_count_before"] == 0
    rows = [
        ("a", "CC", "SUCCESS", -6),
        ("b", "CCC", "SUCCESS", -7),
        ("c", "CCCC", "SUCCESS", -8),
        ("d", "N", "FAILED", None),
        ("e", "O", "PENDING", None),
    ]
    with connect(repo.path) as conn:
        conn.executemany(
            "INSERT INTO mols(id,smi,iteration,parent_id,docking_status,docking_score) VALUES(?,?,1,'seed',?,?)", rows
        )
    status = repo.search_phase_status()
    assert status["active_phase"] == "EXPLORATION"
    assert status["recommended_next_phase"] == "EXPLOITATION"
    assert status["boundary_crossing_iteration_id"] == 1
    assert status["exploration_overshoot"] == 1
    assert status["requested_exploration_fraction"] == 0.4
    assert status["realized_successful_dockings"] == {"EXPLORATION": 3, "EXPLOITATION": 0}
    assert status["remaining_budget"] == 2
    repo.set_iteration_status(1, "COMPLETE")
    assert repo.search_phase_status()["active_phase"] is None
    next_decision = repo.start_iteration(phase_decision={"reason": "Continue on the productive parent"})["phase_decision"]
    assert next_decision["phase"] == "EXPLOITATION"
    assert next_decision["previous_phase"] == "EXPLORATION"
    assert next_decision["remaining_budget"] == 2


@pytest.mark.parametrize(("fraction", "phase"), [(0.0, "EXPLOITATION"), (1.0, "EXPLORATION")])
def test_scheduled_control_at_extreme_fraction(setup_run, fraction, phase):
    repo = setup_run({"mode": "scheduled", "exploration_fraction": fraction})
    assert repo.search_phase_status()["recommended_next_phase"] == phase
    assert repo.start_iteration(phase_decision={"reason": "control"})["phase_decision"]["phase"] == phase


def test_failed_phase_write_rolls_back_iteration_and_concurrent_retry_records_once(setup_run):
    repo = setup_run({"mode": "auto"})
    decision = {"phase": "EXPLORATION", "reason": "Try a distinctive starting family"}
    with connect(repo.path) as conn:
        conn.execute(
            """CREATE TRIGGER refuse_decision BEFORE INSERT ON agent_iteration_phase_decisions
               BEGIN SELECT RAISE(ABORT,'injected failure'); END"""
        )
    import sqlite3
    with pytest.raises(sqlite3.IntegrityError, match="injected failure"):
        repo.start_iteration(phase_decision=decision)
    with connect(repo.path) as conn:
        assert conn.execute("SELECT count(*) FROM agent_iterations").fetchone()[0] == 0
        conn.execute("DROP TRIGGER refuse_decision")
    def try_start():
        try:
            return repo.start_iteration(phase_decision=decision)
        except StateError:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [task.result() for task in [pool.submit(try_start), pool.submit(try_start)]]
    assert sum(result is not None for result in results) == 1
    with connect(repo.path, readonly=True) as conn:
        assert conn.execute("SELECT count(*) FROM agent_iteration_phase_decisions").fetchone()[0] == 1


@pytest.mark.parametrize("decisions", [
    {"phase": "EXPLORATION", "reason": " "},
    {"phase": "EXPLORATION", "reason": "x" * 1025},
    {"phase": "EXPLOITATION", "reason": "valid", "evidence": [{"raw": "x" * 3072}]},
    {"phase": "EXPLOITATION", "reason": "valid", "evidence": [{"score": float("inf")}]},
    {"phase": "EXPLOITATION", "reason": "valid", "remaining_budget": 1001},
    {"phase": "EXPLOITATION", "reason": "valid", "evidence": [1]},
])
def test_phase_decision_evidence_and_authoritative_fields_are_bounded(setup_run, decisions):
    repo = setup_run({"mode": "auto"})
    with pytest.raises(InvalidArgumentsError):
        repo.start_iteration(phase_decision=decisions)
    assert repo.search_phase_status()["latest_decision"] is None
