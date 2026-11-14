"""Run-state rollback policy, offline preparation and corruption fail-closed behavior."""
from contextlib import closing
from pathlib import Path
import json
import sqlite3

import pytest

from crem_agent.cli import main
from crem_agent.errors import DatabaseCorruptionError, DatabasePolicyError
from crem_agent.schema import connect
from crem_agent.service import AgentService
from crem_agent.sqlite_state import check_integrity, prepare_run_database, quarantine_path


def test_new_run_uses_delete_extra_and_no_wal_sidecars(run_db):
    with connect(run_db) as conn:
        assert conn.execute('PRAGMA journal_mode').fetchone()[0] == 'delete'
        assert conn.execute('PRAGMA synchronous').fetchone()[0] == 3
    assert not run_db.with_name(run_db.name+'-wal').exists()
    assert not run_db.with_name(run_db.name+'-shm').exists()


def test_legacy_wal_refused_before_sqlite_open_and_conversion_preserves_rows(run_db, tmp_path, monkeypatch):
    import crem_agent.schema as schema
    raw = sqlite3.connect(run_db)
    raw.execute('PRAGMA journal_mode=WAL')
    raw.execute('SELECT * FROM run_metadata').fetchone()
    original = sqlite3.connect
    def forbidden(*args, **kwargs):
        raise AssertionError('managed access must reject WAL before SQLite opens')
    monkeypatch.setattr(schema.sqlite3, 'connect', forbidden)
    with pytest.raises(DatabasePolicyError):
        connect(run_db, readonly=True)
    monkeypatch.setattr(schema.sqlite3, 'connect', original)
    raw.close()
    with pytest.raises(DatabasePolicyError):
        connect(run_db, readonly=True)  # sealed WAL header also rejected by SQLite mode inspection
    before = run_db.read_bytes()
    backup = tmp_path/'saved.sqlite'
    result = prepare_run_database(run_db, backup)
    assert result['journal_mode'] == 'delete'
    assert result['scientific_state_changed'] is False
    assert backup.is_file() and backup.stat().st_mode & 0o777 == 0o600
    with closing(original(run_db)) as source, closing(original(backup)) as saved:
        assert list(source.iterdump()) == list(saved.iterdump())
        assert source.execute('PRAGMA journal_mode').fetchone()[0] == 'delete'
    assert run_db.read_bytes() != before  # journal header changes, scientific rows do not


def test_offline_conversion_refuses_active_client_and_existing_backup(run_db, tmp_path):
    with closing(sqlite3.connect(run_db)) as raw:
        raw.execute('PRAGMA journal_mode=WAL')
    backup = tmp_path/'saved.sqlite'
    with closing(sqlite3.connect(run_db)) as reader:
        reader.execute('BEGIN')
        reader.execute('SELECT * FROM run_metadata').fetchone()
        with pytest.raises(sqlite3.OperationalError, match='locked'):
            prepare_run_database(run_db, backup)
    assert not backup.exists()
    backup.write_text('preserve me')
    with pytest.raises(FileExistsError):
        prepare_run_database(run_db, backup)
    assert backup.read_text() == 'preserve me'
    with closing(sqlite3.connect(run_db)) as conn:
        assert conn.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'


def test_prepare_cli_produces_validated_backup(run_db, tmp_path, capsys):
    with closing(sqlite3.connect(run_db)) as conn:
        conn.execute('PRAGMA journal_mode=WAL')
    assert main(['prepare-run-sqlite', '--db', str(run_db), '--backup', str(tmp_path/'backup.db')]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['ok'] and result['result']['journal_mode'] == 'delete'


def test_corrupt_database_is_quarantined_and_cannot_resume(tmp_path):
    path = tmp_path/'run.sqlite'
    path.write_bytes(b'not a database')
    with pytest.raises(DatabaseCorruptionError) as first:
        connect(path)
    marker = quarantine_path(path)
    saved = marker.read_bytes()
    assert json.loads(saved)['retryable'] is False
    assert marker.stat().st_mode & 0o777 == 0o600
    for readonly in (True, False):
        with pytest.raises(DatabaseCorruptionError) as repeated:
            connect(path, readonly=readonly)
        assert repeated.value.details['incident_id'] == first.value.details['incident_id']
    assert marker.read_bytes() == saved and path.read_bytes() == b'not a database'


def test_index_corruption_detected_before_service_and_no_repair(run_db):
    # Point a populated index at an empty index B-tree in a disposable fixture.
    with closing(sqlite3.connect(run_db)) as conn:
        conn.executescript('CREATE TABLE fixture_values(value); INSERT INTO fixture_values VALUES(1);'
                          'CREATE INDEX fixture_populated ON fixture_values(value);'
                          'CREATE TABLE fixture_empty(value); CREATE INDEX fixture_unpopulated ON fixture_empty(value);')
        page = conn.execute("SELECT rootpage FROM sqlite_master WHERE name='fixture_unpopulated'").fetchone()[0]
        conn.execute('PRAGMA writable_schema=ON')
        conn.execute("UPDATE sqlite_master SET rootpage=? WHERE name='fixture_populated'", (page,))
        conn.commit()
    before = run_db.read_bytes()
    with pytest.raises(DatabaseCorruptionError):
        AgentService(run_db)
    assert run_db.read_bytes() == before
    assert quarantine_path(run_db).exists()


@pytest.mark.parametrize('stage', ['dispatch', 'snapshot'])
def test_rpc_corruption_latches_and_rejects_reads_and_writes_after_restart(run_db, tmp_path, monkeypatch, stage):
    import crem_agent.server as server_module
    from crem_agent.server import AgentRPCServer
    from test_rpc_boundary import _store_with_run
    store = _store_with_run(tmp_path, run_db)
    callbacks = []
    def corrupt(*args, **kwargs):
        raise sqlite3.DatabaseError('database disk image is malformed')
    server = AgentRPCServer(tmp_path/'agent.sock', store, service_factory=AgentService,
        after_dispatch=corrupt if stage == 'snapshot' else lambda *args: callbacks.append(args))
    request = {'run_id':'test-run','tool':'summary','params':{}}
    if stage == 'dispatch':
        monkeypatch.setattr(server_module, 'dispatch_tool', corrupt)
    else:
        request.update(tool='record_custom_analysis', params={'analysis_type':'TEST','parameters':{},'result':{},'provenance':{}})
    first = server.request_response(request)
    assert first['error'] == 'DATABASE_CORRUPT' and not first['details']['retryable']
    assert not callbacks  # no extra snapshot attempt after discovering corruption
    identity = first['details']['incident_id']
    restarted = AgentRPCServer(tmp_path/'other.sock', store, service_factory=AgentService)
    for instance in (server, restarted):
        for tool, params in [('summary', {}), ('stop_run', {'reason':'ERROR'})]:
            response = instance.request_response({'run_id':'test-run','tool':tool,'params':params})
            assert response['error'] == 'DATABASE_CORRUPT'
            assert response['details']['incident_id'] == identity
    with closing(sqlite3.connect(store.db_path('test-run'))) as conn:
        assert conn.execute('SELECT final_stop_reason FROM run_metadata').fetchone()[0] is None


def test_busy_error_is_not_quarantined(tmp_path):
    from crem_agent.sqlite_state import corruption_error
    assert corruption_error(sqlite3.OperationalError('database is locked')) is None


def test_startup_recovers_interrupted_transaction_without_losing_commits(run_db, tmp_path):
    import subprocess, sys
    with connect(run_db) as conn:
        conn.execute('CREATE TABLE crash_fixture(payload BLOB)')
    script = """
import sqlite3, sys, os
conn=sqlite3.connect(sys.argv[1])
conn.execute('PRAGMA cache_size=1')
conn.execute('BEGIN IMMEDIATE')
conn.execute('UPDATE run_metadata SET n_seeds=999')
for i in range(30): conn.execute('INSERT INTO crash_fixture VALUES(?)',(b'x'*65536,))
os._exit(17)
"""
    result = subprocess.run([sys.executable, '-c', script, str(run_db)])
    assert result.returncode == 17
    assert run_db.with_name(run_db.name+'-journal').exists()
    service = AgentService.resume(run_db)
    assert service.metadata['n_seeds'] == 10
    with connect(run_db, readonly=True) as conn:
        assert conn.execute('SELECT COUNT(*) FROM crash_fixture').fetchone()[0] == 0
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    assert not quarantine_path(run_db).exists()


def test_policy_probe_does_not_release_process_sqlite_locks(run_db):
    import subprocess, sys
    from crem_agent.sqlite_state import require_run_policy
    with connect(run_db) as writer:
        writer.execute('BEGIN EXCLUSIVE')
        require_run_policy(run_db)
        script = """
import sqlite3,sys
try:
 conn=sqlite3.connect(sys.argv[1],timeout=0)
 conn.execute('SELECT * FROM run_metadata').fetchone()
 print('UNLOCKED')
except sqlite3.OperationalError as exc:
 print('LOCKED' if exc.sqlite_errorcode==sqlite3.SQLITE_BUSY else str(exc))
"""
        reader = subprocess.run([sys.executable,'-c',script,str(run_db)],capture_output=True,text=True)
        assert reader.returncode == 0 and reader.stdout.strip() == 'LOCKED'


def test_quarantine_stops_isolated_launch_before_authentication(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import crem_agent.isolated as isolated
    from crem_agent.sqlite_state import quarantine_database
    root = tmp_path/'broken'
    root.mkdir()
    error = DatabaseCorruptionError()
    quarantine_database(root/'run.sqlite', error)
    monkeypatch.setattr(isolated, '_regular_executable', lambda *args: pytest.fail('preflight ran for quarantined state'))
    config = SimpleNamespace(validate=lambda: None, state_root=tmp_path, run_id='broken')
    with pytest.raises(DatabaseCorruptionError):
        isolated.run_isolated(config)


@pytest.mark.parametrize('category,exception', [('DATABASE_CORRUPT', DatabaseCorruptionError), ('DATABASE_POLICY_REQUIRED', DatabasePolicyError)])
def test_rpc_client_preserves_nonretryable_database_categories(monkeypatch, category, exception):
    from contextlib import nullcontext
    from types import SimpleNamespace
    import crem_agent.rpc as rpc
    client = SimpleNamespace(connect=lambda *args: None,sendall=lambda *args: None,shutdown=lambda *args: None)
    monkeypatch.setattr(rpc.socket,'socket',lambda *args: nullcontext(client))
    monkeypatch.setattr(rpc,'recv_message',lambda *args: {'ok':False,'error':category,'message':'database failure','details':{'incident_id':'a'*32}})
    with pytest.raises(exception) as caught:
        rpc.call('/unused.sock','run','summary',{})
    assert caught.value.details['retryable'] is False


def test_unsafe_quarantine_record_remains_nonretryable(tmp_path):
    from crem_agent.sqlite_state import check_quarantine
    path = tmp_path/'run.sqlite'
    quarantine_path(path).write_text('')
    with pytest.raises(DatabaseCorruptionError) as caught:
        check_quarantine(path)
    assert caught.value.details['retryable'] is False


@pytest.mark.parametrize('suffix', ['-wal','-shm','-journal','.quarantine.json'])
def test_preparation_rejects_sidecar_paths_as_backups(run_db, suffix):
    from crem_agent.errors import ConfigurationError
    before = run_db.read_bytes()
    with pytest.raises(ConfigurationError, match='reserved sidecar'):
        prepare_run_database(run_db, str(run_db)+suffix)
    assert run_db.read_bytes() == before


@pytest.mark.parametrize('failure', [DatabaseCorruptionError, DatabasePolicyError])
def test_readiness_never_retries_database_operator_errors(tmp_path, monkeypatch, failure):
    from types import SimpleNamespace
    import crem_agent.isolated as isolated
    calls = []
    def fail(*args):
        calls.append(1)
        raise failure()
    monkeypatch.setattr(isolated, 'rpc_call', fail)
    monkeypatch.setattr(isolated.time, 'sleep', lambda *args: pytest.fail('nonretryable error was retried'))
    with pytest.raises(failure):
        isolated._wait_for_service(tmp_path/'agent.sock','run',SimpleNamespace(is_alive=lambda:True))
    assert calls == [1]


def test_stress_harness_checks_both_journal_policies(tmp_path):
    import subprocess,sys
    from pathlib import Path
    script = Path(__file__).resolve().parents[1]/'example/sqlite_lifecycle_stress.py'
    output = subprocess.run([sys.executable,str(script),'--root',str(tmp_path/'disposable'),'--iterations','6'],
                            text=True,capture_output=True,timeout=30)
    assert output.returncode == 0, output.stderr
    report = json.loads(output.stdout)
    assert [case['policy'] for case in report['cases']] == ['original_wal','rollback_scoped']
    assert report['cases'][1]['synchronous'] == 3
    assert all(case['result']=='PASS' and case['writes_committed']==6 for case in report['cases'])


@pytest.mark.parametrize('category,exception', [('DATABASE_CORRUPT', DatabaseCorruptionError), ('DATABASE_POLICY_REQUIRED', DatabasePolicyError)])
def test_isolated_child_preserves_database_operator_errors(category, exception):
    import sys
    from crem_agent.isolated import _run_child
    response = {'ok': False, 'error': category, 'message': 'operator review required',
                'details': {'incident_id': 'b'*32}}
    command = [sys.executable, '-c', 'import json; print(json.dumps('+repr(response)+', indent=2)); raise SystemExit(2)']
    with pytest.raises(exception) as caught:
        _run_child(command)
    assert caught.value.details['retryable'] is False
    if category == 'DATABASE_CORRUPT':
        assert caught.value.details['incident_id'] == 'b'*32


def test_publication_does_not_delete_another_connections_wal(tmp_path):
    from crem_agent.errors import ConfigurationError
    from crem_agent.util import finalize_sqlite
    path = tmp_path/'publication.sqlite'
    with closing(sqlite3.connect(path)) as active:
        active.execute('PRAGMA journal_mode=WAL')
        active.execute('CREATE TABLE evidence(id INTEGER)')
        active.commit()
        with pytest.raises(ConfigurationError, match='sidecars remain'):
            finalize_sqlite(path)
        assert Path(str(path)+'-wal').is_file()
        assert Path(str(path)+'-shm').is_file()
