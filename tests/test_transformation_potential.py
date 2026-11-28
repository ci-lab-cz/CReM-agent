import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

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
