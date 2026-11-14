"""Connection ownership and transaction guarantees, independent of garbage collection."""
from contextlib import closing
import gc
import sqlite3

import pytest

from crem_agent.schema import connect


def assert_closed(conn):
    with pytest.raises(sqlite3.ProgrammingError, match='closed'):
        conn.execute('SELECT 1')


def test_scope_commits_and_closes_with_gc_disabled(tmp_path):
    path = tmp_path / 'state.db'
    enabled = gc.isenabled()
    gc.disable()
    try:
        for i in range(30):
            with connect(path) as conn:
                conn.execute('CREATE TABLE IF NOT EXISTS items(id PRIMARY KEY)')
                conn.execute('INSERT INTO items VALUES(?)', (i,))
            assert_closed(conn)
        with connect(path, readonly=True) as reader:
            assert reader.execute('SELECT COUNT(*) FROM items').fetchone()[0] == 30
        assert_closed(reader)
    finally:
        if enabled:
            gc.enable()


@pytest.mark.parametrize('failure', [RuntimeError, KeyboardInterrupt])
def test_exception_rolls_back_and_closes(tmp_path, failure):
    path = tmp_path / 'state.db'
    with connect(path) as conn:
        conn.execute('CREATE TABLE items(id PRIMARY KEY)')
    with pytest.raises(failure):
        with connect(path) as writer:
            writer.execute('INSERT INTO items VALUES(1)')
            raise failure('interrupted')
    assert_closed(writer)
    with connect(path, readonly=True) as reader:
        assert reader.execute('SELECT COUNT(*) FROM items').fetchone()[0] == 0


def test_failed_commit_closes_and_rolls_back(tmp_path):
    path = tmp_path / 'state.db'
    with connect(path) as conn:
        conn.executescript('CREATE TABLE parent(id PRIMARY KEY); CREATE TABLE child(id REFERENCES parent(id) DEFERRABLE INITIALLY DEFERRED)')
    with pytest.raises(sqlite3.IntegrityError):
        with connect(path) as conn:
            conn.execute('INSERT INTO child VALUES(1)')
    assert_closed(conn)
    with connect(path, readonly=True) as reader:
        assert reader.execute('SELECT COUNT(*) FROM child').fetchone()[0] == 0


def test_connection_initialization_failure_closes(monkeypatch, tmp_path):
    import crem_agent.schema as schema
    original = sqlite3.connect
    created = []
    class BrokenSetup(schema._ClosingConnection):
        def execute(self, *args, **kwargs):
            raise sqlite3.OperationalError('setup failed')
    def tracking(*args, **kwargs):
        kwargs['factory'] = BrokenSetup
        conn = original(*args, **kwargs)
        created.append(conn)
        return conn
    monkeypatch.setattr(schema.sqlite3, 'connect', tracking)
    with pytest.raises(sqlite3.OperationalError, match='setup failed'):
        connect(tmp_path / 'state.db')
    with pytest.raises(sqlite3.ProgrammingError, match='closed'):
        created[0].cursor()


def test_borrowed_repository_connection_is_not_closed(repo):
    with connect(repo.path, readonly=True) as conn:
        assert repo.generated_success_count(conn) == 0
        assert conn.execute('SELECT 1').fetchone()[0] == 1
    assert_closed(conn)


@pytest.mark.parametrize('filename', ['state.db', 'state ?#%.db'])
def test_snapshot_connections_close_after_success_and_failure(monkeypatch, tmp_path, filename):
    import crem_agent.isolated as isolated
    source, target = tmp_path / filename, tmp_path / 'snapshot.db'
    with connect(source) as conn:
        conn.execute('CREATE TABLE items(id PRIMARY KEY)')
        conn.execute('INSERT INTO items VALUES(1)')
    original = sqlite3.connect
    created = []
    fail = False
    class Tracked(sqlite3.Connection):
        def backup(self, *args, **kwargs):
            if fail:
                raise sqlite3.OperationalError('backup failed')
            return super().backup(*args, **kwargs)
    def tracking(*args, **kwargs):
        conn = original(*args, factory=Tracked, **kwargs)
        created.append(conn)
        return conn
    monkeypatch.setattr(isolated.sqlite3, 'connect', tracking)
    isolated.refresh_snapshot(source, target)
    assert len(created) == 2
    for conn in created:
        assert_closed(conn)
    with closing(original(target)) as check:
        assert check.execute('SELECT COUNT(*) FROM items').fetchone()[0] == 1
    fail = True
    with pytest.raises(sqlite3.OperationalError, match='backup failed'):
        isolated.refresh_snapshot(source, target)
    assert len(created) == 4
    for conn in created:
        assert_closed(conn)


def test_finalization_closes_before_publication_io(monkeypatch, tmp_path):
    import crem_agent.util as util
    path = tmp_path / 'publish.db'
    with connect(path) as conn:
        conn.execute('CREATE TABLE items(id PRIMARY KEY)')
    original_connect, original_open = sqlite3.connect, util.os.open
    created = []
    def tracking(*args, **kwargs):
        conn = original_connect(*args, **kwargs)
        created.append(conn)
        return conn
    def checked_open(*args, **kwargs):
        for conn in created:
            assert_closed(conn)
        return original_open(*args, **kwargs)
    monkeypatch.setattr(util.sqlite3, 'connect', tracking)
    monkeypatch.setattr(util.os, 'open', checked_open)
    util.finalize_sqlite(path)
    assert created
    for conn in created:
        assert_closed(conn)
