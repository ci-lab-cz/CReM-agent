"""Localized connection compatibility for pinned CReM's path-only API."""
from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path
from types import FunctionType

from crem import crem as upstream_crem
from crem.db import get_db_info as upstream_get_db_info

from .errors import ConfigurationError


def validate_sealed_database(path: Path) -> None:
    if not path.is_file():
        raise ConfigurationError("CReM fragment DB must be an existing regular file")
    try:
        with path.open("rb") as stream:
            if stream.read(16) != b"SQLite format 3\0":
                raise ConfigurationError("CReM fragment DB has an invalid SQLite header")
        wal = Path(str(path) + "-wal")
        for suffix in ("-wal", "-journal", "-shm"):
            sidecar = Path(str(path) + suffix)
            if sidecar.is_symlink() or (sidecar.exists() and (
                not sidecar.is_file()
                or (suffix != "-shm" and sidecar.stat().st_size > 0)
                or (suffix == "-shm" and not wal.exists())
            )):
                raise ConfigurationError(
                    f"CReM fragment DB is not sealed ({suffix} sidecar); "
                    "an administrator must seal it before immutable access"
                )
    except OSError as exc:
        raise ConfigurationError("CReM fragment DB cannot be read or validated") from exc


def connect_immutable(database, *args, **kwargs):
    if sqlite3.sqlite_version_info < (3, 22, 0):
        raise ConfigurationError("immutable CReM access requires SQLite 3.22 or newer")
    uri = Path(database).resolve().as_uri() + "?mode=ro&immutable=1"
    kwargs["uri"] = True
    return sqlite3.connect(uri, *args, **kwargs)


class _ImmutableSQLite:
    @staticmethod
    def connect(database, *args, **kwargs):
        # Upstream interpolates the unescaped filename into this exact wrapper.
        # Strip only that wrapper; '?' and '%' can belong to the actual filename.
        value = str(database)
        if kwargs.get("uri") and value.startswith("file:") and value.endswith("?mode=ro"):
            value = value[5:-len("?mode=ro")]
        return connect_immutable(value, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(sqlite3, name)


# Execute the installed upstream implementation in a private namespace. Do not
# mutate crem.sqlite3 or the process-wide sqlite3 module: other databases and
# external CReM users must keep their own connection semantics. ncores=1 is
# already enforced by the adapter, so upstream worker pickling is not needed.
_spec = importlib.util.spec_from_file_location(
    "crem_agent._immutable_crem", upstream_crem.__file__
)
crem = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(crem)
crem.sqlite3 = _ImmutableSQLite()

# Retain upstream metadata/schema discovery, replacing only its RO opener.
get_db_info = FunctionType(
    upstream_get_db_info.__code__,
    {**upstream_get_db_info.__globals__, "_connect_ro": connect_immutable},
    upstream_get_db_info.__name__, upstream_get_db_info.__defaults__,
    upstream_get_db_info.__closure__,
)
