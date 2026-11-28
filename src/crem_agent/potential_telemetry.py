"""Bounded, operator-side journal for transformation-potential observations."""

from contextlib import contextmanager
import fcntl
import os
import stat

from .errors import InvalidArgumentsError, StateError
from .util import canonical_json, utcnow


MAX_RECORD_BYTES = 16 * 1024
MAX_JOURNAL_BYTES = 64 * 1024 * 1024


def _append(stream, record):
    try:
        payload = (canonical_json({**record, "timestamp": utcnow()}) + "\n").encode("utf-8")
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise InvalidArgumentsError("transformation potential telemetry requires bounded UTF-8 JSON") from exc
    if len(payload) > MAX_RECORD_BYTES:
        raise StateError("transformation potential telemetry record exceeds its bound")
    if stream.write(payload) != len(payload):
        raise OSError("short journal write")


@contextmanager
def potential_query_journal(db_path, context):
    """Reserve room for start and outcome before executing an observed query."""
    path = db_path.with_name(db_path.name + ".transformation-potential.jsonl")
    query_id = context["query_id"]
    unavailable = f"transformation potential telemetry unavailable (query_id={query_id})"

    def append(event, fields):
        try:
            _append(stream, {"event": event, "query_id": query_id, **fields})
        except OSError as exc:
            raise StateError(unavailable) from exc

    try:
        fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except OSError as exc:
        raise StateError(unavailable) from exc
    with os.fdopen(fd, "ab", buffering=0) as stream:
        try:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077 or info.st_nlink != 1):
                raise StateError("transformation potential telemetry requires a private regular journal")
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            size = os.fstat(stream.fileno()).st_size
            if size and os.pread(stream.fileno(), 1, size - 1) != b"\n":
                raise StateError("transformation potential telemetry has a partial trailing record; query was not executed")
            if size + 2 * MAX_RECORD_BYTES > MAX_JOURNAL_BYTES:
                raise StateError("transformation potential telemetry capacity reached; query was not executed")
        except OSError as exc:
            raise StateError(unavailable) from exc
        append("started", context)
        yield lambda outcome: append("finished", outcome)
