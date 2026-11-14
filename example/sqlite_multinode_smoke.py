#!/usr/bin/env python3
"""PBS-only, disposable two-node rollback-locking and crash-recovery validation."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import platform
import sqlite3
import subprocess
import sys
import time

from crem_agent.schema import connect
from crem_agent.sqlite_state import check_integrity


def child(root, role):
    db = root/'synthetic.sqlite'
    if role.startswith('locked-'):
        try:
            with closing(sqlite3.connect(db.as_uri()+'?mode=rw',uri=True,timeout=0)) as conn:
                conn.execute('SELECT * FROM run_state' if role == 'locked-read' else 'BEGIN IMMEDIATE').fetchall()
        except sqlite3.OperationalError as exc:
            assert getattr(exc,'sqlite_errorcode',None) == sqlite3.SQLITE_BUSY
            return {'blocked':True,'host':platform.node()}
        raise AssertionError('cross-node exclusive locking was not enforced')
    if role == 'crash-worker':
        conn = sqlite3.connect(db,timeout=5)
        conn.execute('PRAGMA cache_size=1')
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('UPDATE run_state SET version=999')
        for _ in range(30): conn.execute('INSERT INTO crash_payload VALUES(?)',(b'x'*65536,))
        os._exit(17)
    maximum = 0
    for i in range(250):
        with connect(db,readonly=True) as conn:
            conn.execute('BEGIN')
            value = conn.execute('SELECT version FROM run_state').fetchone()[0]
            count = conn.execute('SELECT COUNT(*) FROM events').fetchone()[0]
            assert value == count+1, 'cross-node reader saw partial transaction'
            maximum = max(maximum,value)
        if i == 0: (root/'reader.ready').write_text('ready\n')
        time.sleep(.005)
    return {'host':platform.node(),'reads':250,'max_version_seen':maximum}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,required=True)
    parser.add_argument('--child',choices=['locked-read','locked-write','reader','crash','crash-worker'])
    args=parser.parse_args()
    root=args.root.resolve()
    if args.child:
        if args.child == 'crash':
            worker = subprocess.run([sys.executable, str(Path(__file__).resolve()),
                                     '--root', str(root), '--child', 'crash-worker'], timeout=30)
            result = {'returncode': worker.returncode}
        else:
            result = child(root,args.child)
        (root/('child-'+args.child+'.json')).write_text(json.dumps(result)+'\n')
        return
    nodes=Path(os.environ['PBS_NODEFILE']).read_text().splitlines()
    if len(set(nodes)) < 2:
        raise RuntimeError('two distinct allocated PBS nodes are required')
    root.mkdir(exist_ok=False)
    db=root/'synthetic.sqlite'
    with connect(db) as conn:
        conn.executescript('CREATE TABLE run_state(version INTEGER); INSERT INTO run_state VALUES(1);'
                          'CREATE TABLE events(id INTEGER PRIMARY KEY); CREATE TABLE crash_payload(data BLOB);')
    def command(role):
        return ['pbsdsh','-n','1','--','env','PYTHONPATH='+os.environ['PYTHONPATH'],sys.executable,
                str(Path(__file__).resolve()),'--root',str(root),'--child',role]
    def remote(role):
        return subprocess.run(command(role),capture_output=True,text=True,timeout=40)
    with connect(db) as writer:
        writer.execute('BEGIN EXCLUSIVE')
        for role in ['locked-read','locked-write']:
            result=remote(role)
            assert result.returncode == 0, result.stderr
            assert json.loads((root/('child-'+role+'.json')).read_text())['blocked'] is True
    reader=subprocess.Popen(command('reader'),stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
    try:
        deadline=time.monotonic()+20
        while not (root/'reader.ready').exists():
            if reader.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError('remote reader did not become ready')
            time.sleep(.02)
        for version in range(2,102):
            with connect(db) as conn:
                conn.execute('BEGIN IMMEDIATE')
                conn.execute('INSERT INTO events VALUES(?)',(version,))
                conn.execute('UPDATE run_state SET version=?',(version,))
            time.sleep(.002)
        output,error=reader.communicate(timeout=40)
        assert reader.returncode == 0, error
        observed=json.loads((root/'child-reader.json').read_text())
        assert observed['host'] != platform.node() and observed['max_version_seen'] > 1
    finally:
        if reader.poll() is None:
            reader.terminate()
            try: reader.wait(timeout=5)
            except subprocess.TimeoutExpired:
                reader.kill(); reader.wait()
    crashed=remote('crash')
    crash_code = json.loads((root/'child-crash.json').read_text())['returncode']
    assert crashed.returncode == 0 and crash_code == 17 and Path(str(db)+'-journal').is_file()
    check_integrity(db)  # normal SQLite hot-journal recovery, not manual repair
    with connect(db) as conn:
        assert conn.execute('SELECT version FROM run_state').fetchone()[0] == 101
        assert conn.execute('SELECT COUNT(*) FROM crash_payload').fetchone()[0] == 0
        conn.execute('INSERT INTO events VALUES(102)')
        conn.execute('UPDATE run_state SET version=102')
    check_integrity(db)
    report={'result':'PASS','nodes':[platform.node(),observed['host']], 'sqlite_version':sqlite3.sqlite_version,
            'journal_mode':'delete','remote_read_checks':observed['reads'],'exclusive_read_blocked':True,
            'exclusive_write_blocked':True,'crash_exit_code':crash_code,
            'recovered_committed_version':101,'resumed_committed_version':102,'integrity':'ok'}
    (root/'report.json').write_text(json.dumps(report,indent=2)+'\n')
    print(json.dumps(report,indent=2))


if __name__ == '__main__':
    main()
