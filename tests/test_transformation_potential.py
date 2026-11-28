import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from crem_agent import crem_adapter
from crem_agent.crem_adapter import CReMDatabase, _compatible_query_worker, crem
from crem_agent.errors import ChemistryError, ConfigurationError


@pytest.fixture
def potential_db(tmp_path):
    path = tmp_path / "potential ?#.db"
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            PRAGMA user_version=2;
            CREATE TABLE frags_h(core_smi_h_id INTEGER PRIMARY KEY, smi TEXT);
            CREATE TABLE frags(core_smi_id INTEGER PRIMARY KEY, core_smi TEXT,
                core_smi_h_id INTEGER, mw REAL, logp REAL, rtb INTEGER,
                tpsa REAL, fcsp3 REAL);
            CREATE TABLE envs(env_id INTEGER PRIMARY KEY, env TEXT);
            INSERT INTO frags_h VALUES(1,'C'),(2,'CC'),(3,'CO');
            INSERT INTO frags VALUES(1,'C[*:1]',1,16,0,0,0,1),
                (2,'CC[*:1]',2,30,0,0,0,1),(3,'O[*:1]',3,32,0,0,20,0);
            INSERT INTO envs VALUES(1,'O-C-C-[*:1]'),(2,'C-C-O-[*:1]'),
                (3,'O-C-[*:1]'),(4,'C-C-[*:1]'),(5,'O-C-[*:1]');
            CREATE TABLE radius3(env_id INTEGER, core_smi_id INTEGER,
                core_num_atoms INTEGER, dist2 INTEGER, test_set INTEGER, other_set INTEGER);
            INSERT INTO radius3 VALUES(1,1,1,0,3,0),(2,1,1,0,4,0),(2,2,2,0,8,0),
                (3,1,1,0,10,0),(3,3,1,0,6,0),(4,3,1,0,0,10);
            CREATE TABLE radius4 AS SELECT * FROM radius3 WHERE 0;
        """)
    return path


def test_grow_counts_occurrences_exactly_and_honors_sites_parameters_and_radius(potential_db):
    db = CReMDatabase(potential_db, "test_set", 3, 4)
    result = db.transformation_potential("grow", "CCO", 3)
    assert result["occurrence_count"] == 3  # methyl in two contexts, ethyl in one
    assert result["complete"] and not result["truncated"]
    assert result["heavy_atoms"] == 3
    assert result["limits"]["memory_limit_enforced"]
    assert db.transformation_potential("grow", "CCO", 3, replace_ids=[0])["occurrence_count"] == 1
    assert db.transformation_potential("grow", "CCO", 3, replace_ids=[2])["occurrence_count"] == 2
    assert db.transformation_potential("grow", "CCO", 4)["occurrence_count"] == 0
    assert db.transformation_potential("grow", "CCO", 3, parameters={
        "min_freq": 4, "mw": {"range": [15, 18]},
    })["occurrence_count"] == 1


def test_mutate_excludes_equal_source_core_and_other_set(potential_db):
    db = CReMDatabase(potential_db, "test_set", 3, 4)
    result = db.transformation_potential("mutate", "CCO", 3,
        parameters={"min_size": 1, "max_size": 1, "min_inc": 0, "max_inc": 0})
    assert result["complete"] and result["occurrence_count"] == 1
    assert result["effective_parameters"]["replace_cycles"] == "partial_exo"
    assert not result["geometry_filter_applied"]
    assert result["occurrence_count"] != db.compatible_fragments(
        operation="mutate", smiles="CCO", radius=3, replace_ids=[0],
        parameters={"min_size": 1, "max_size": 1, "min_inc": 0, "max_inc": 0},
    )["total_compatible"]


def test_exact_cap_and_truncation_without_assembly(potential_db, monkeypatch):
    db = CReMDatabase(potential_db, "test_set", 3, 4)
    def unexpected(*args, **kwargs):
        pytest.fail("a count must not assemble products")
    monkeypatch.setattr(crem, "mutate_mol", unexpected)
    monkeypatch.setattr(crem, "grow_mol", unexpected)
    monkeypatch.setattr(crem, "get_mols_from_replacements", unexpected)
    opts = dict(operation="grow", smiles="CCO", radius=3, replace_ids=None,
                effective=db._potential_parameters("grow", None))
    assert db._count_transformation_potential(**opts, cap=3)["complete"]
    limited = db._count_transformation_potential(**opts, cap=2)
    assert limited["status"] == "truncated"
    assert limited["occurrence_count"] == 2 and not limited["complete"]


@pytest.mark.parametrize("options, error", [
    ({"operation": "link"}, ConfigurationError),
    ({"radius": True}, ConfigurationError),
    ({"replace_ids": [True]}, ConfigurationError),
    ({"replace_ids": [0, 0]}, ConfigurationError),
    ({"replace_ids": [99]}, ConfigurationError),
    ({"smiles": "not a molecule"}, ChemistryError),
    ({"parameters": {"return_frag_smi_only": True}}, ConfigurationError),
    ({"parameters": {"min_atoms": 1}}, ConfigurationError),
])
def test_invalid_and_fixed_options(potential_db, options, error):
    db = CReMDatabase(potential_db, "test_set", 3, 4,
                     fixed_parameters={"grow": {"min_atoms": 2}})
    with pytest.raises(error):
        db.transformation_potential(**({"operation": "grow", "smiles": "CCO", "radius": 3} | options))


def test_concurrent_immutable_counts_and_deadline(potential_db):
    db = CReMDatabase(potential_db, "test_set", 3, 4)
    before = potential_db.stat()
    with sqlite3.connect(potential_db) as writer:
        writer.execute("BEGIN EXCLUSIVE")
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(lambda _: db.transformation_potential("grow", "CCO", 3), range(3)))
        writer.rollback()
    assert [r["occurrence_count"] for r in results] == [3, 3, 3]
    after = potential_db.stat()
    assert (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns)
    assert not Path(str(potential_db) + "-journal").exists()
    urgent = CReMDatabase(potential_db, "test_set", 3, 4, compatible_query_timeout_seconds=0.001)
    result = urgent.transformation_potential("grow", "CCO", 3)
    assert result["status"] == "timeout" and result["occurrence_count"] is None
    assert not result["complete"]


def test_worker_reports_a_memory_limit_without_fabricating_a_count(potential_db, monkeypatch):
    import multiprocessing

    def out_of_memory(self, **kwargs):
        raise MemoryError
    monkeypatch.setattr(CReMDatabase, "_count_transformation_potential", out_of_memory)
    monkeypatch.setattr("crem_agent.crem_adapter._set_address_space_limit", lambda _: True)
    receive, send = multiprocessing.Pipe(duplex=False)
    try:
        _compatible_query_worker(send, {
            "path": str(potential_db), "fragment_set": "test_set", "radius_min": 3, "radius_max": 4,
            "memory_mb": 1024, "timeout_seconds": 1, "potential": {},
        })
        assert receive.recv() == {"kind": "limited", "termination_reason": "memory_limit"}
    finally:
        receive.close()
        send.close()


@pytest.fixture
def potential_process(monkeypatch):
    """Control process exit, signals and pipe messages without OS timing races."""
    attempts = []

    def configure(*, exit_on=None, answer=None, poll_error=None, cleanup_error=None):
        class Process:
            alive = False
            exitcode = None

            def start(self):
                attempts.append("start")
                self.alive = True

            def is_alive(self):
                return self.alive

            def join(self, timeout):
                attempts.append(("join", timeout))
                if exit_on == "join" and timeout == 0.05:
                    self.alive = False

            def terminate(self):
                attempts.append("terminate")
                if cleanup_error is not None:
                    raise cleanup_error
                if exit_on == "terminate":
                    self.alive = False

            def kill(self):
                attempts.append("kill")
                if exit_on == "kill":
                    self.alive = False

            def close(self):
                assert not self.alive

        def poll(timeout):
            assert 0 <= timeout <= 15
            if poll_error is not None:
                raise poll_error
            return answer is not None

        process = Process()
        receive = SimpleNamespace(poll=poll, recv=lambda: answer, close=lambda: None)
        send = SimpleNamespace(close=lambda: None)
        ctx = SimpleNamespace(Pipe=lambda **_: (receive, send), Process=lambda **_: process)
        monkeypatch.setattr(crem_adapter.multiprocessing, "get_context", lambda _: ctx)
        return process

    monkeypatch.setattr(crem_adapter, "_UNREAPED_POTENTIAL_WORKERS", [])
    return configure, attempts


@pytest.mark.parametrize("exit_on, answer, expected, attempts", [
    ("join", {"kind": "result", "result": {"status": "complete", "complete": True,
                                          "occurrence_count": 0}}, "complete", []),
    ("terminate", None, "timeout", ["terminate", ("join", 2)]),
    ("kill", None, "timeout", ["terminate", ("join", 2), "kill", ("join", 2)]),
    ("join", {"kind": "limited", "termination_reason": "memory_limit"}, "resource_limit", []),
])
def test_potential_cleanup_keeps_result_after_worker_stops(
        potential_db, potential_process, exit_on, answer, expected, attempts):
    configure, observed = potential_process
    configure(exit_on=exit_on, answer=answer)
    db = CReMDatabase(potential_db, "test_set", 3, 4)
    result = db.transformation_potential("grow", "CCO", 3)
    assert result["status"] == expected
    assert result["occurrence_count"] == (0 if expected == "complete" else None)
    assert observed == ["start", ("join", 0.05), *attempts]


@pytest.mark.parametrize("answer", [
    None,
    {"kind": "result", "result": {"status": "complete", "complete": True, "occurrence_count": 8}},
])
def test_stuck_potential_worker_fails_and_blocks_further_launches(
        potential_db, potential_process, answer, caplog):
    configure, attempts = potential_process
    stuck = configure(answer=answer)
    db = CReMDatabase(potential_db, "test_set", 3, 4)
    failed = db.transformation_potential("grow", "CCO", 3)
    assert failed["status"] == "worker_cleanup_failed"
    assert failed["occurrence_count"] is None
    assert not failed["complete"] and not failed["truncated"]
    assert "cleanup failed" in caplog.text
    assert attempts == ["start", ("join", 0.05), "terminate", ("join", 2), "kill", ("join", 2)]

    configure(exit_on="terminate")
    reopened = CReMDatabase(potential_db, "test_set", 3, 4)
    blocked = reopened.transformation_potential("grow", "CCO", 3)
    assert blocked["status"] == "worker_cleanup_failed" and blocked["occurrence_count"] is None
    assert attempts.count("start") == 1

    stuck.alive = False
    assert reopened.transformation_potential("grow", "CCO", 3)["status"] == "timeout"
    assert ("join", 0) in attempts
    assert attempts.count("start") == 2


def test_interrupted_potential_query_preserves_interrupt_and_blocks_launch(
        potential_db, potential_process, caplog):
    configure, attempts = potential_process
    configure(poll_error=KeyboardInterrupt())
    db = CReMDatabase(potential_db, "test_set", 3, 4)
    with pytest.raises(KeyboardInterrupt):
        db.transformation_potential("grow", "CCO", 3)
    assert "cleanup failed" in caplog.text
    configure()
    assert db.transformation_potential("grow", "CCO", 3)["status"] == "worker_cleanup_failed"
    assert attempts.count("start") == 1


def test_interrupt_during_potential_cleanup_blocks_launch(
        potential_db, potential_process, caplog):
    configure, attempts = potential_process
    configure(cleanup_error=KeyboardInterrupt())
    db = CReMDatabase(potential_db, "test_set", 3, 4)
    with pytest.raises(KeyboardInterrupt):
        db.transformation_potential("grow", "CCO", 3)
    assert "cleanup failed" in caplog.text
    configure()
    assert db.transformation_potential("grow", "CCO", 3)["status"] == "worker_cleanup_failed"
    assert attempts == ["start", ("join", 0.05), "terminate"]


def test_potential_worker_cleanup_failure_is_journaled_without_scientific_changes(
        tmp_path, potential_db, potential_process):
    from crem_agent.config import RunConfig
    from crem_agent.service import AgentService, initialize_run

    config = RunConfig(output_db=tmp_path / "run.sqlite", crem_db=potential_db, crem_set="test_set",
                       radius_min=3, radius_max=4,
                       search_strategy={"mode": "original", "transformation_potential": True})
    initialize_run(config)
    service = AgentService.resume(config.output_db, config)
    configure, _ = potential_process
    configure()
    before = config.output_db.read_bytes()
    result = service.get_transformation_potential("grow", 3, smiles="CCO")
    assert result["status"] == "worker_cleanup_failed" and result["occurrence_count"] is None
    journal = config.output_db.with_name(config.output_db.name + ".transformation-potential.jsonl")
    started, finished = map(json.loads, journal.read_text().splitlines())
    assert started["query_id"] == finished["query_id"] == result["query_id"]
    assert finished["status"] == "worker_cleanup_failed"
    assert finished["occurrence_count"] is None and not finished["complete"]
    assert config.output_db.read_bytes() == before
