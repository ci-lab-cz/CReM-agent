import multiprocessing
import sqlite3
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from multiprocessing.pool import ThreadPool

import pytest
from crem import crem as upstream

from crem_agent.crem_adapter import CReMDatabase
from crem_agent.crem_sqlite import connect_immutable, crem
from crem_agent.errors import ConfigurationError


@pytest.fixture
def fragment_db(tmp_path):
    path = tmp_path / "fragments ?#% ü.db"
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            PRAGMA user_version=2;
            CREATE TABLE frags_h(core_smi_h_id INTEGER PRIMARY KEY, smi TEXT);
            CREATE TABLE frags(core_smi_id INTEGER PRIMARY KEY, core_smi TEXT,
                core_smi_h_id INTEGER, mw REAL, logp REAL, rtb INTEGER,
                tpsa REAL, fcsp3 REAL);
            CREATE TABLE envs(env_id INTEGER PRIMARY KEY, env TEXT);
            INSERT INTO frags_h VALUES(1,'CCO');
            INSERT INTO frags VALUES(1,'*CCO',1,46,0,0,20,1);
            INSERT INTO envs VALUES(1,'unmatched');
        """)
        for radius in range(1, 6):
            conn.execute(f"CREATE TABLE radius{radius}(env_id INTEGER, core_smi_id INTEGER, "
                         "core_num_atoms INTEGER, dist2 INTEGER, test_set INTEGER)")
            conn.execute(f"INSERT INTO radius{radius} VALUES(1,1,3,0,10)")
    return path


def _reader(path):
    database = CReMDatabase(path, "test_set")
    return database.info["version"], database.seed_fragments(limit=1)[0]["capped_smiles"]


def test_metadata_queries_and_escaped_path(fragment_db):
    assert _reader(fragment_db) == (2, "CCO")
    assert crem.__load_convention(str(fragment_db), 3)["user_version"] == 2
    with crem.sqlite3.connect(str(fragment_db)) as conn:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("DELETE FROM frags")
    with crem.sqlite3.connect(f"file:{fragment_db}?mode=ro", uri=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM frags").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("DELETE FROM frags")


def test_missing_database_is_not_created(tmp_path):
    path = tmp_path / "missing.db"
    with pytest.raises(ConfigurationError, match="existing regular file"):
        CReMDatabase(path, "test_set")
    with pytest.raises(sqlite3.OperationalError):
        connect_immutable(path)
    assert not path.exists()


def test_unsupported_sqlite_fails_closed(fragment_db, monkeypatch):
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 21, 0))
    with pytest.raises(ConfigurationError, match="SQLite 3.22"):
        connect_immutable(fragment_db)


def test_invalid_header_rejected(tmp_path):
    path = tmp_path / "invalid.db"
    path.write_bytes(b"not SQLite")
    with pytest.raises(ConfigurationError, match="header"):
        CReMDatabase(path, "test_set")


@pytest.mark.parametrize("suffix", ["-wal", "-journal", "-shm"])
def test_unsealed_sidecars_rejected_without_deletion(fragment_db, suffix):
    sidecar = Path(str(fragment_db) + suffix)
    sidecar.write_bytes(b"unsealed")
    with pytest.raises(ConfigurationError, match="not sealed"):
        CReMDatabase(fragment_db, "test_set")
    assert sidecar.read_bytes() == b"unsealed"


def test_empty_wal_has_no_pending_content(fragment_db):
    Path(str(fragment_db) + "-wal").touch()
    Path(str(fragment_db) + "-shm").write_bytes(b"old shared memory")
    assert _reader(fragment_db) == (2, "CCO")


def test_missing_set_rejected(fragment_db):
    with pytest.raises(ConfigurationError, match="unavailable"):
        CReMDatabase(fragment_db, "missing_set")


def test_concurrent_immutable_readers_ignore_sqlite_lock(fragment_db):
    before = fragment_db.stat()
    # A conventional exclusive lock would prevent ordinary readers. Immutable
    # readers must still succeed; the lock holder makes no database changes.
    with sqlite3.connect(fragment_db) as lock:
        lock.execute("BEGIN EXCLUSIVE")
        with ProcessPoolExecutor(max_workers=20,
                                 mp_context=multiprocessing.get_context("spawn")) as pool:
            assert list(pool.map(_reader, [str(fragment_db)] * 40)) == [(2, "CCO")] * 40
        lock.rollback()
    after = fragment_db.stat()
    assert (before.st_size, before.st_mtime_ns, before.st_ctime_ns) == (
        after.st_size, after.st_mtime_ns, after.st_ctime_ns)
    assert not any(Path(str(fragment_db) + suffix).exists()
                   for suffix in ("-wal", "-shm", "-journal"))


def test_upstream_sqlite_module_is_unchanged():
    assert upstream.sqlite3 is sqlite3
    assert crem.sqlite3 is not sqlite3


@pytest.mark.parametrize("operation,smiles,second", [
    ("grow_mol", "CCO", None), ("mutate_mol", "CCCO", None),
    ("link_mols", "CCO", "CCN"), ("make_cycle", "CCCCCC", None),
])
def test_scientific_outputs_match_upstream(tmp_path, monkeypatch, operation, smiles, second):
    from crem.db import create_db
    from crem.scripts import cremdb_create
    from rdkit import Chem

    # A single worker thread builds only this disposable fixture, avoiding any
    # host forkserver socket requirement in the unit suite.
    monkeypatch.setattr(cremdb_create, "Pool", ThreadPool)
    path = tmp_path / "scientific.db"
    create_db(["CCO", "CCN", "CCCC", "CCCO", "c1ccccc1", "C1CCCCC1"],
              path, "test_set", radii=(3, 4, 5), ncpu=1, verbose=False)
    CReMDatabase(path, "test_set")
    args = [Chem.MolFromSmiles(smiles)]
    if second:
        args.append(Chem.MolFromSmiles(second))
    kwargs = dict(db_name=str(path), radius=3, set_names="test_set",
                  ncores=1, seed=0xF00D, return_rxn=True, return_rxn_freq=True)
    expected = list(getattr(upstream, operation)(*args, **kwargs))
    assert list(getattr(crem, operation)(*args, **kwargs)) == expected
    if operation in {"grow_mol", "mutate_mol"}:
        assert expected


@pytest.mark.parametrize("operation,second", [("grow", None), ("mutate", None),
                                              ("link", "CCN"), ("make_cycle", None)])
def test_transformations_use_immutable_connections(fragment_db, operation, second, monkeypatch):
    import crem_agent.crem_sqlite as module
    real_connect = module.connect_immutable
    opened = []

    def tracked(database, *args, **kwargs):
        conn = real_connect(database, *args, **kwargs)
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("DELETE FROM frags")
        opened.append(str(database))
        return conn

    monkeypatch.setattr(module, "connect_immutable", tracked)
    database = CReMDatabase(fragment_db, "test_set")
    opened.clear()
    assert list(database._generate(
        operation=operation, smiles="CCCCCC" if operation == "make_cycle" else "CCO",
        radius=3, second_smiles=second,
        replace_ids=[0, 5] if operation == "make_cycle" else [0],
        replace_ids_2=[0] if second else None,
        parameters={}, filter_func=None,
    )) == []
    assert len(opened) >= 2  # convention metadata plus the replacement-query connection
