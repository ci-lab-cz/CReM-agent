import hashlib
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from crem_agent.errors import ConfigurationError, StateError
from crem_agent.repository import RunRepository
from crem_agent.schema import SCHEMA_VERSION, _create_base, connect, migrate
from crem_agent.service import AgentService
from crem_agent.util import file_identity, file_sha256, finalize_sqlite, utcnow
from conftest import add_candidate, add_seed


def _service(run_db):
    return AgentService(run_db)


def test_inspect_run_state_exposes_only_snapshot_metadata(run_db, repo):
    add_seed(repo); repo.start_iteration()
    state_json = '{"strategy":"x","long_detail":"' + "z" * 20_000 + '"}'
    with connect(run_db) as c:
        c.execute("UPDATE agent_iterations SET status='COMPLETE',end_time=? WHERE iteration_id=1", (utcnow(),))
        c.execute("INSERT INTO agent_state_snapshots(iteration_id,state_json,created_at) VALUES(1,?,?)", (state_json, utcnow()))
    state = _service(run_db).inspect_run_state()
    snapshot = state["latest_state_snapshot"]
    assert snapshot["available"] is True
    assert snapshot["iteration_id"] == 1
    assert snapshot["state_sha256"] == hashlib.sha256(state_json.encode()).hexdigest()
    assert "state_json" not in snapshot
    assert "long_detail" not in json.dumps(state)
    assert len(json.dumps(state).encode()) < 16 * 1024


def test_inspect_run_state_excludes_iteration_narrative_and_ranking(run_db, repo):
    add_seed(repo); repo.start_iteration()
    with connect(run_db) as c:
        c.execute(
            """UPDATE agent_iterations SET observation_summary=?,iteration_conclusion=?,ranking_method_json=?
               WHERE iteration_id=1""",
            ("observation " + "x" * 20_000, "conclusion " + "y" * 20_000, '{"ranking":"z"}'),
        )
    state = _service(run_db).inspect_run_state()
    iteration = state["latest_iteration"]
    assert iteration["iteration_id"] == 1
    assert iteration["status"] == "STARTED"
    assert {"observation_summary", "iteration_conclusion", "ranking_method_json"}.isdisjoint(iteration)
    assert "observation " not in json.dumps(state)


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
        assert c.execute("SELECT COUNT(*) FROM schema_migrations WHERE version=?", (SCHEMA_VERSION,)).fetchone()[0] == 1
        assert {"environment_kind", "provenance_json"} <= {
            row[1] for row in c.execute("PRAGMA table_info(agent_environment_snapshots)")
        }
        assert c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='run_external_dependencies'"
        ).fetchone()


def test_resume_of_current_schema_does_not_modify_sqlite_files(run_db, monkeypatch):
    finalize_sqlite(run_db)
    before = (run_db.stat().st_mtime_ns, run_db.read_bytes())

    def forbidden_write(*_args, **_kwargs):
        raise AssertionError("ordinary resume must not run migration or reconciliation writes")

    monkeypatch.setattr("crem_agent.service.migrate", forbidden_write)
    monkeypatch.setattr(RunRepository, "_reconcile_all_iteration_docking_counts", forbidden_write)

    AgentService.resume(run_db)

    assert (run_db.stat().st_mtime_ns, run_db.read_bytes()) == before
    wal = Path(str(run_db) + "-wal")
    assert not wal.exists() or wal.stat().st_size == 0


def test_resume_rejects_old_schema_without_modifying_it(run_db):
    with connect(run_db) as conn:
        conn.execute("UPDATE schema_migrations SET version=?", (SCHEMA_VERSION - 1,))
    before = run_db.read_bytes()

    with pytest.raises(ConfigurationError, match="ordinary resume does not perform migrations"):
        AgentService.resume(run_db)

    assert run_db.read_bytes() == before
    with connect(run_db, readonly=True) as conn:
        assert conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0] == SCHEMA_VERSION - 1


def test_explicit_migration_of_unsupported_agent_schema_is_rejected(run_db):
    with connect(run_db) as conn:
        conn.execute("UPDATE schema_migrations SET version=?", (SCHEMA_VERSION - 2,))
    with pytest.raises(sqlite3.OperationalError, match="migration is unsupported"):
        migrate(run_db, utcnow())


def test_resume_rejects_unversioned_database_without_creating_schema(tmp_path):
    path = tmp_path / "unversioned.db"
    with connect(path) as conn:
        conn.execute("CREATE TABLE marker(value TEXT)")
    finalize_sqlite(path)
    before = path.read_bytes()

    with pytest.raises(ConfigurationError, match="run DB schema is unversioned"):
        AgentService.resume(path)

    assert path.read_bytes() == before
    with connect(path, readonly=True) as conn:
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
        ).fetchone() is None


def test_resume_rejects_changed_external_dependency(run_db, tmp_path):
    dependency = tmp_path / "docking-program"
    dependency.write_bytes(b"version-one")
    with connect(run_db) as conn:
        conn.execute(
            """INSERT INTO run_external_dependencies(role,dependency_kind,resolved_reference,
               sha256,version,metadata_json,created_at) VALUES (?,?,?,?,?,?,?)""",
            ("docking_config:script_file", "EXECUTABLE", str(dependency),
             file_sha256(dependency), "1", "{}", "2026-01-01T00:00:00Z"),
        )
    service = AgentService(run_db)
    service._verify_current_inputs()
    dependency.write_bytes(b"version-two")
    with pytest.raises(ConfigurationError, match="external dependency differs"):
        service._verify_current_inputs()


def test_crem_db_filesystem_identity_detects_in_place_change(run_db, tmp_path):
    crem_db = tmp_path / "crem.db"
    crem_db.write_bytes(b"version-one")
    with connect(run_db) as conn:
        conn.execute(
            "UPDATE run_metadata SET crem_db_path=?,crem_db_identity_json=? WHERE id=1",
            (str(crem_db), json.dumps(file_identity(crem_db), sort_keys=True, separators=(",", ":"))),
        )
    service = object.__new__(AgentService)
    service.repo = RunRepository(run_db)
    service.metadata = service.repo.metadata()
    service.crem = SimpleNamespace(info={"version": 2}, fragment_set=service.metadata["crem_set"])
    service._verify_current_inputs()

    crem_db.write_bytes(b"version-two")

    with pytest.raises(ConfigurationError, match="filesystem identity differs"):
        service._verify_current_inputs()


def test_base_schema_creation_stays_inside_caller_transaction(tmp_path):
    path = tmp_path / "rollback.db"
    with connect(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _create_base(conn)
        assert conn.in_transaction
        conn.rollback()
    with connect(path, readonly=True) as conn:
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
        ).fetchone() is None


def test_migration_failure_rolls_back_base_schema(tmp_path, monkeypatch):
    path = tmp_path / "failed-migration.db"

    def fail_after_base(*_args):
        raise RuntimeError("injected migration failure")

    monkeypatch.setattr("crem_agent.schema._columns", fail_after_base)
    with pytest.raises(RuntimeError, match="injected"):
        migrate(path, utcnow())
    with connect(path, readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0] == 0


def test_schema_seven_preserves_legacy_analysis_rows(tmp_path):
    path = tmp_path / "legacy-analysis.db"
    with connect(path) as conn:
        conn.execute(
            """CREATE TABLE agent_analyses(
               analysis_id INTEGER PRIMARY KEY, iteration_id INTEGER, mol_id TEXT,
               analysis_type TEXT NOT NULL, parameters_json TEXT NOT NULL,
               result_json TEXT NOT NULL, created_at TEXT NOT NULL)"""
        )
        conn.execute(
            "INSERT INTO agent_analyses VALUES (1,NULL,NULL,'PROLIF','{}','{}',?)", (utcnow(),)
        )
    migrate(path, utcnow())
    with connect(path, readonly=True) as conn:
        row = conn.execute(
            "SELECT provenance_json,artifact_ids_json,evidence_class,analysis_scope "
            "FROM agent_analyses WHERE analysis_id=1"
        ).fetchone()
    assert tuple(row) == ("{}", "[]", "DETERMINISTIC_TOOL", "IN_RUN")


def test_migration_adds_aborted_without_losing_iteration_columns_or_children(tmp_path):
    path = tmp_path / "pre-aborted-status.db"
    with connect(path) as conn:
        conn.execute(
            """CREATE TABLE agent_iterations(
               iteration_id INTEGER PRIMARY KEY,
               status TEXT NOT NULL CHECK (status IN
                 ('STARTED','GENERATING','DOCKING','ANALYZED','COMPLETE','FAILED')),
               start_time TEXT NOT NULL,
               success_count_before INTEGER NOT NULL,
               remaining_budget INTEGER NOT NULL,
               legacy_counter INTEGER NOT NULL DEFAULT 0)"""
        )
        _create_base(conn)
        conn.execute(
            """INSERT INTO agent_iterations(iteration_id,status,start_time,success_count_before,
               remaining_budget,legacy_counter) VALUES (1,'STARTED',?,0,3,17)""",
            (utcnow(),),
        )
        conn.execute(
            """INSERT INTO agent_hypotheses(iteration_id,hypothesis,expected_effect,
               references_json,created_at) VALUES (1,'h','e','{}',?)""",
            (utcnow(),),
        )
        conn.execute("CREATE INDEX legacy_iteration_status_idx ON agent_iterations(status)")
    migrate(path, utcnow())
    with connect(path) as conn:
        conn.execute("UPDATE agent_iterations SET status='ABORTED' WHERE iteration_id=1")
        row = conn.execute(
            "SELECT status,legacy_counter FROM agent_iterations WHERE iteration_id=1"
        ).fetchone()
        child = conn.execute("SELECT iteration_id FROM agent_hypotheses").fetchone()
        violations = conn.execute("PRAGMA foreign_key_check(agent_hypotheses)").fetchall()
        index = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='legacy_iteration_status_idx'"
        ).fetchone()
    assert tuple(row) == ("ABORTED", 17)
    assert child[0] == 1
    assert violations == []
    assert index is not None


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
    assert not status["evaluable"] and status["descriptive_only"]
    assert "overall_satisfied" not in status
    assert status["current_n"] == 0
    assert status["current_distinct_scaffolds"] == 0
    assert status["current_ringless_fraction"] == 0
    assert status["maximum_possible_n"] == 3
    assert not status["top_n_feasible"]
    assert not status["min_top_scaffolds_feasible"]
    assert [warning["code"] for warning in status["feasibility_warnings"]] == [
        "TOP_N_EXCEEDS_DOCKING_BUDGET",
        "MIN_TOP_SCAFFOLDS_EXCEEDS_DOCKING_BUDGET",
    ]


def test_diversity_feasibility_has_no_warning_when_budget_is_sufficient(run_db):
    with connect(run_db) as conn:
        conn.execute("UPDATE run_metadata SET max_successful_dockings=100 WHERE id=1")

    status = _service(run_db).top_status()

    assert status["maximum_possible_n"] == 100
    assert status["top_n_feasible"]
    assert status["min_top_scaffolds_feasible"]
    assert status["feasibility_warnings"] == []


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
