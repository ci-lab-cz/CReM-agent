from __future__ import annotations

import argparse
import errno
import json
import sqlite3


_EXPECTED_FILESYSTEM_ERRNOS = {
    errno.EACCES, errno.EPERM, errno.ENOENT, errno.ENOTDIR, errno.EISDIR,
    errno.EROFS, errno.ENOSPC, errno.EDQUOT,
}


class CLIError(Exception):
    def __init__(self, category: str, message: str, *, details=None):
        super().__init__(message)
        self.category = category
        self.details = details


class StructuredArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise CLIError("InvalidArguments", message)


def safe_message(exc: BaseException) -> str:
    message = " ".join(str(exc).split())
    return (message or type(exc).__name__)[:1000]


def error_envelope(category: str, exc: BaseException | str) -> dict:
    message = exc if isinstance(exc, str) else safe_message(exc)
    result = {"ok": False, "error": category, "message": message}
    if getattr(exc, 'details', None) is not None:
        result['details'] = exc.details
    return result


def translate_database_error(exc: sqlite3.Error) -> CLIError:
    from .sqlite_state import corruption_error
    error = corruption_error(exc)
    if error is not None:
        return CLIError(error.error_code, str(error), details=error.details)
    return CLIError("DatabaseError", safe_message(exc))


def translate_filesystem_error(exc: OSError) -> CLIError:
    if isinstance(exc, FileNotFoundError):
        return CLIError("FileNotFound", safe_message(exc))
    if isinstance(exc, PermissionError):
        return CLIError("PermissionDenied", safe_message(exc))
    if exc.errno in _EXPECTED_FILESYSTEM_ERRNOS:
        return CLIError("FilesystemError", safe_message(exc))
    raise exc


def parse_json_object(text: str) -> dict:
    try:
        value = json.loads(text) if text.strip() else {}
    except (json.JSONDecodeError, UnicodeError, TypeError) as exc:
        raise CLIError("InvalidArguments", f"invalid JSON payload: {safe_message(exc)}") from exc
    if not isinstance(value, dict):
        raise CLIError("InvalidArguments", "JSON payload must be an object")
    return value
