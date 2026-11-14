#!/usr/bin/env python3
"""Synthetic WAL stress on a NEW disposable directory; never opens existing run DBs.

Run on an allocated node separately on local scratch and campaign-like storage.
Compare original WAL transaction scopes with scoped-close rollback journaling. Passing
this workload is not proof that historical corruption is fixed.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import gc
import hashlib
import json
from pathlib import Path
import platform
import sqlite3
import subprocess
import sys
import threading
import time

from crem_agent.schema import connect


def original_connect(path, readonly=False):
    """Baseline connection policy from master before scoped-close hardening."""
    conn = sqlite3.connect(path.resolve().as_uri() + '?mode=ro' if readonly else str(path),
                           uri=readonly, timeout=90)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys=ON')
    conn.execute('PRAGMA query_only=ON' if readonly else 'PRAGMA journal_mode=WAL')
    if not readonly:
        conn.execute('PRAGMA synchronous=FULL')
    return conn


def verify(conn):
    conn.execute('BEGIN')
    snapshots = conn.execute('SELECT COUNT(*) FROM agent_state_snapshots').fetchone()[0]
    events = conn.execute('SELECT COUNT(*) FROM agent_provider_history_events').fetchone()[0]
    if events != snapshots * 3:
        raise AssertionError(f'inconsistent snapshot: states={snapshots}, events={events}')
    return snapshots


def run_case(directory, iterations, scoped, snapshot_directory=None):
    directory.mkdir()
    if snapshot_directory is not None:
        snapshot_directory.mkdir()
    db = directory / 'synthetic.sqlite'
    snapshot = (snapshot_directory or directory) / 'snapshot.sqlite'
    with closing(sqlite3.connect(db)) as conn:
        conn.execute('PRAGMA journal_mode=' + ('DELETE' if scoped else 'WAL'))
        conn.executescript('''PRAGMA synchronous=FULL;
            CREATE TABLE agent_state_snapshots(snapshot_id INTEGER PRIMARY KEY,iteration_id INTEGER UNIQUE,state_json TEXT,created_at TEXT);
            CREATE TABLE agent_provider_history_events(event_id INTEGER PRIMARY KEY,session_id TEXT,event_key TEXT UNIQUE,iteration INTEGER,event_json TEXT,UNIQUE(session_id,event_id));
            CREATE INDEX idx_history_session ON agent_provider_history_events(session_id,event_id);
            CREATE INDEX idx_history_iteration ON agent_provider_history_events(iteration,event_id);''')
    with closing(sqlite3.connect(db)) as source, closing(sqlite3.connect(snapshot)) as target:
        source.backup(target)
    opener = connect if scoped else original_connect
    with closing(opener(db)) as probe:
        synchronous = probe.execute('PRAGMA synchronous').fetchone()[0]
    barrier = threading.Barrier(4)
    counts = dict(reads=0, backups=0, checkpoint_requests=0)
    lock = threading.Lock()
    payload = json.dumps({'current_strategy': {'synthetic': 'x' * 16000}, 'next_step_priorities': ['synthetic only']})
    started = time.perf_counter()
    def writer():
        barrier.wait(timeout=30)
        for iteration in range(1, iterations + 1):
            with opener(db) as conn:
                conn.execute('BEGIN IMMEDIATE')
                conn.execute('INSERT INTO agent_state_snapshots VALUES(?,?,?,?)', (iteration,iteration,payload,'synthetic'))
                for event in range(3):
                    conn.execute('INSERT INTO agent_provider_history_events VALUES(?,?,?,?,?)',
                        (iteration*3+event,'synthetic-session',f'event-{iteration}-{event}',iteration,payload[:2048]))
    def reader(path):
        barrier.wait(timeout=30)
        for _ in range(iterations):
            with opener(path, readonly=True) as conn:
                verify(conn)
            with lock:
                counts['reads'] += 1
    def backup_and_checkpoint():
        barrier.wait(timeout=30)
        for _ in range(max(1, iterations // 6)):
            if scoped:
                with closing(sqlite3.connect(db.resolve().as_uri()+'?mode=ro',uri=True,timeout=90)) as source, closing(sqlite3.connect(snapshot,timeout=90)) as target:
                    source.backup(target)
            else:
                with sqlite3.connect(db.resolve().as_uri()+'?mode=ro',uri=True,timeout=90) as source, sqlite3.connect(snapshot,timeout=90) as target:
                    source.backup(target)
            with opener(db) as checkpoint:
                # PASSIVE is an ordinary concurrent checkpoint; never remove sidecars.
                checkpoint.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone()
            with lock:
                counts['backups'] += 1
                counts['checkpoint_requests'] += 1
    errors = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(writer),pool.submit(reader,db),pool.submit(reader,snapshot),pool.submit(backup_and_checkpoint)]
        for future in futures:
            try:
                future.result()
            except Exception as exc:
                errors.append(dict(error=type(exc).__name__,message=str(exc),
                    sqlite_errorname=getattr(exc,'sqlite_errorname',None)))
    elapsed = time.perf_counter() - started
    # Collect baseline connections before final verification; production must not rely on this.
    gc.collect()
    checks = {}
    for path in (db, snapshot):
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)) as conn:
            try:
                checks[path.name] = [r[0] for r in conn.execute('PRAGMA integrity_check')]
            except sqlite3.Error as exc:
                checks[path.name] = [f'{type(exc).__name__}: {exc}']
    states = None
    try:
        with closing(sqlite3.connect(db.resolve().as_uri()+'?mode=ro',uri=True)) as conn:
            states = verify(conn)
    except Exception as exc:
        errors.append(dict(error=type(exc).__name__,message=str(exc)))
    if states != iterations:
        errors.append(dict(error='IncompleteWrites',expected=iterations,actual=states))
    return dict(policy='rollback_scoped' if scoped else 'original_wal', synchronous=synchronous, seconds=round(elapsed,3),
                iterations=iterations, writes_committed=states, **counts,
                integrity=checks,errors=errors,
                result='PASS' if not errors and all(v==['ok'] for v in checks.values()) else 'FAIL')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,required=True,help='NEW directory, refused if already present')
    parser.add_argument('--iterations',type=int,default=120)
    parser.add_argument('--snapshot-root',type=Path,help='optional NEW local directory for snapshots of a shared-storage database')
    args = parser.parse_args()
    if not 1 <= args.iterations <= 1000:
        parser.error('iterations must be 1..1000')
    args.root.mkdir(parents=False,exist_ok=False)
    if args.snapshot_root is not None:
        args.snapshot_root.mkdir(parents=False,exist_ok=False)
    filesystem = subprocess.run(['findmnt','-n','-o','FSTYPE','-T',str(args.root)],capture_output=True,text=True)
    with closing(sqlite3.connect(':memory:')) as conn:
        source_id = conn.execute('SELECT sqlite_source_id()').fetchone()[0]
    document = dict(host=platform.node(),python=sys.version.split()[0],executable=sys.executable,
        sqlite_version=sqlite3.sqlite_version,sqlite_source_id=source_id,
        connection_source_sha256=hashlib.sha256(Path(sys.modules[connect.__module__].__file__).read_bytes()).hexdigest(),
        harness_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        filesystem=filesystem.stdout.strip() or 'unknown',root=str(args.root),
        snapshot_root=str(args.snapshot_root or args.root),
        purpose='synthetic validation only; does not establish historical root cause',cases=[])
    for scoped in (False,True):
        name = 'scoped' if scoped else 'original'
        document['cases'].append(run_case(args.root/name,args.iterations,scoped,
            args.snapshot_root/name if args.snapshot_root is not None else None))
        (args.root/'report.json').write_text(json.dumps(document,indent=2)+'\n')
    print(json.dumps(document,indent=2))
    return 0 if all(c['result']=='PASS' for c in document['cases']) else 1


if __name__ == '__main__':
    raise SystemExit(main())
