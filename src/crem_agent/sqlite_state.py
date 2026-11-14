"""Fail-closed run-state policy, quarantine and explicit offline WAL preparation.

This module does not open or change the immutable CReM fragment database.
"""
from contextlib import closing
import json
import logging
import os
from pathlib import Path
import sqlite3

from .errors import ConfigurationError, DatabaseCorruptionError, DatabasePolicyError
from .util import fsync_directory, utcnow


def corruption_error(exc):
    if isinstance(exc, DatabaseCorruptionError):
        return exc
    if not isinstance(exc, sqlite3.Error):
        return None
    code = getattr(exc, 'sqlite_errorcode', 0) or 0
    if (code & 255) not in {getattr(sqlite3, 'SQLITE_CORRUPT', 11), getattr(sqlite3, 'SQLITE_NOTADB', 26)} and not any(
        text in str(exc).lower() for text in ('database disk image is malformed', 'file is not a database')):
        return None
    return DatabaseCorruptionError(sqlite_errorname=getattr(exc, 'sqlite_errorname', None))


def database_response_error(response):
    details = response.get('details')
    if not isinstance(details, dict):
        details = {}
    if response.get('error') == 'DATABASE_CORRUPT':
        return DatabaseCorruptionError(incident_id=details.get('incident_id'),
                                       sqlite_errorname=details.get('sqlite_errorname'))
    if response.get('error') == 'DATABASE_POLICY_REQUIRED':
        return DatabasePolicyError()
    return None


def quarantine_path(path):
    return Path(str(Path(path).resolve()) + '.quarantine.json')


def check_quarantine(path):
    marker = quarantine_path(path)
    if marker.exists() or marker.is_symlink():
        # A malformed marker must not re-enable access either.
        if marker.is_symlink():
            raise DatabaseCorruptionError()
        try:
            record = json.loads(marker.read_text())
            incident = record['incident_id']
            if not isinstance(incident, str) or len(incident) != 32 or any(c not in '0123456789abcdef' for c in incident):
                raise ValueError()
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise DatabaseCorruptionError() from exc
        raise DatabaseCorruptionError(incident_id=incident, sqlite_errorname=record.get('sqlite_errorname'))


def quarantine_database(path, error):
    marker = quarantine_path(path)
    record = dict(error.details, error=error.error_code, detected_at=utcnow(), sqlite_version=sqlite3.sqlite_version)
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
        fd = os.open(marker, flags, 0o600)
        with os.fdopen(fd, 'w') as stream:
            json.dump(record, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        fsync_directory(marker.parent)
    except FileExistsError:
        pass  # Preserve the first incident, never overwrite evidence.
    except OSError:
        logging.getLogger(__name__).exception('could not persist run-database quarantine incident=%s', error.details['incident_id'])


def require_run_policy(path):
    check_quarantine(path)
    # Do not open/read/close the DB as a plain file: closing an unrelated file
    # descriptor for the same inode can cancel this process's POSIX SQLite locks.
    for suffix in ('-wal', '-shm'):
        sidecar = Path(str(path) + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            raise DatabasePolicyError()


def recover_run_journal(path):
    """Let SQLite recover a hot rollback journal after interruption; never delete it."""
    require_run_policy(path)
    if Path(str(path) + '-journal').exists():
        from .schema import connect
        with connect(path) as conn:
            conn.execute('PRAGMA schema_version').fetchone()


def check_integrity(path):
    from .schema import connect
    recover_run_journal(path)
    with connect(path, readonly=True) as conn:
        rows = conn.execute('PRAGMA integrity_check(1)').fetchall()
    if [r[0] for r in rows] != ['ok']:
        error = DatabaseCorruptionError(sqlite_errorname='SQLITE_CORRUPT')
        quarantine_database(path, error)
        raise error


def prepare_run_database(path, backup):
    """Operator-only conversion; callers must stop ALL clients first. Never repair."""
    path, backup = Path(path).resolve(strict=True), Path(backup).absolute()
    check_quarantine(path)
    forbidden = {path, quarantine_path(path), *(Path(str(path)+suffix) for suffix in ('-wal','-shm','-journal'))}
    if backup.resolve() in forbidden:
        raise ConfigurationError('backup must differ from the authoritative database and its reserved sidecar paths')
    with closing(sqlite3.connect(path.as_uri()+'?mode=rw', uri=True, timeout=0)) as conn:
        required = {'run_metadata', 'mols', 'agent_iterations'}
        present = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not required <= present or conn.execute('SELECT id FROM run_metadata WHERE id=1').fetchone() is None:
            raise ConfigurationError('not an initialized CReM-agent run database')
        conn.execute('PRAGMA synchronous=EXTRA')
        conn.execute('PRAGMA locking_mode=EXCLUSIVE')
        conn.execute('BEGIN EXCLUSIVE')
        try:
            if [r[0] for r in conn.execute('PRAGMA integrity_check(1)')] != ['ok']:
                error = DatabaseCorruptionError(sqlite_errorname='SQLITE_CORRUPT')
                quarantine_database(path, error)
                raise error
        finally:
            conn.rollback()
        # EXCLUSIVE locking mode retains the lock until close, including publication.
        fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        os.close(fd)
        with closing(sqlite3.connect(backup)) as target:
            conn.backup(target)
            if target.execute('PRAGMA journal_mode=DELETE').fetchone()[0].lower() != 'delete':
                raise ConfigurationError('backup rollback journal policy could not be established')
            if [r[0] for r in target.execute('PRAGMA integrity_check(1)')] != ['ok']:
                raise ConfigurationError('backup integrity failed; original journal policy was not changed')
        with backup.open('rb') as stream:
            os.fsync(stream.fileno())
        fsync_directory(backup.parent)
        result = conn.execute('PRAGMA journal_mode=DELETE').fetchone()[0]
        if result.lower() != 'delete':
            raise ConfigurationError('could not establish DELETE journal mode; stop all database clients')
    check_integrity(path)
    return {'journal_mode': 'delete', 'backup': str(backup), 'scientific_state_changed': False}
