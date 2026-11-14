from __future__ import annotations

import fcntl
import hashlib
import importlib.metadata
import json
import os
import re
import sqlite3
import stat
import subprocess
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from urllib.parse import urlsplit, urlunsplit

from .errors import ConfigurationError, StateError


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def canonical_json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def file_sha256(path: Path, chunk_size: int = 8 * 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


def file_identity(path: Path | str) -> dict[str, int]:
    """Return the cheap authoritative identity used for the large immutable CReM DB."""
    info = os.stat(path, follow_symlinks=True)
    if not stat.S_ISREG(info.st_mode):
        raise OSError(f"not a regular file: {path}")
    return {
        "st_dev": info.st_dev,
        "st_ino": info.st_ino,
        "st_size": info.st_size,
        "st_mtime_ns": info.st_mtime_ns,
        "st_ctime_ns": info.st_ctime_ns,
    }


def relative_run_path(path: Path, run_root: Path) -> str:
    """Store a run-owned path relative to its movable authoritative root."""
    root = run_root.resolve(strict=True)
    resolved = path.resolve(strict=True)
    try:
        relative = resolved.relative_to(root)
    except ValueError as exc:
        raise ConfigurationError(f"run-owned path escapes run root: {path}") from exc
    if not relative.parts:
        raise ConfigurationError("run-owned path may not identify the run root itself")
    return relative.as_posix()


def resolve_run_path(run_root: Path, stored_path: str | Path, *, strict: bool = True) -> Path:
    """Resolve a stored RUN_OWNED path and reject absolute/traversing/symlink escapes."""
    value = Path(stored_path)
    if value.is_absolute() or not value.parts or any(part in {"", ".", ".."} for part in value.parts):
        raise ConfigurationError(f"invalid relative run-owned path: {stored_path}")
    root = run_root.resolve(strict=True)
    candidate = (root / value).resolve(strict=strict)
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ConfigurationError(f"run-owned path escapes run root: {stored_path}") from exc
    return candidate


def finalize_sqlite(path: Path) -> None:
    """Checkpoint a completed SQLite file and leave no publication sidecars."""
    with closing(sqlite3.connect(path)) as conn:
        busy, log_frames, checkpointed = conn.execute(
            "PRAGMA wal_checkpoint(TRUNCATE)"
        ).fetchone()
        if busy or log_frames != checkpointed:
            raise ConfigurationError("SQLite WAL could not be fully checkpointed for publication")
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(path) + suffix)
        if sidecar.exists():
            raise ConfigurationError("SQLite publication sidecars remain; another connection may still be open")
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def fsync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _process_start_token(pid: int) -> str | None:
    try:
        return Path(f"/proc/{pid}/stat").read_text().split()[21]
    except (OSError, IndexError):
        return None


def acquire_initialization_lock(path: Path) -> int:
    """Acquire a stale-safe exclusive lock and return its held file descriptor."""
    payload = {
        "pid": os.getpid(), "process_start": _process_start_token(os.getpid()),
        "created": time.time(),
    }
    for _attempt in range(3):
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(fd)
            raise StateError(f"initialization is already active: {path.name}") from exc
        try:
            current = path.stat()
        except FileNotFoundError:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
            continue
        opened = os.fstat(fd)
        if (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino):
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
            continue
        try:
            os.ftruncate(fd, 0)
            encoded = json.dumps(payload, sort_keys=True).encode()
            offset = 0
            while offset < len(encoded):
                offset += os.write(fd, encoded[offset:])
            os.fsync(fd)
            return fd
        except Exception:
            path.unlink(missing_ok=True)
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
            raise
    raise StateError(f"could not acquire stable initialization lock: {path}")


def release_initialization_lock(path: Path, fd: int) -> None:
    """Release without permitting contenders to lock an unlinked stale inode."""
    try:
        path.unlink(missing_ok=True)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def source_tree_sha256(root: Path) -> str:
    """Hash tracked scientific source/config content independent of Git dirty state."""
    digest = hashlib.sha256()
    if (root / "src").is_dir():
        files = [
            root / "pyproject.toml",
            *(root / "src").rglob("*.py"),
            *(root / "src" / "crem_agent" / "templates").glob("*.md"),
        ]
    else:
        # Installed wheels/venvs do not retain the repository's src/ layout.
        files = [*root.rglob("*.py"), *(root / "templates").glob("*.md")]
    for path in sorted((p for p in files if p.is_file()), key=lambda p: p.relative_to(root).as_posix()):
        relative = path.relative_to(root).as_posix().encode()
        digest.update(len(relative).to_bytes(4, "big"))
        digest.update(relative)
        with path.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
    return digest.hexdigest()


def stable_child_seed(master: int, *identifiers: object) -> int:
    payload = canonical_json([master, *identifiers]).encode()
    return int.from_bytes(hashlib.sha256(payload).digest()[:8], "big") & 0x7FFFFFFF


def git_commit(path: Path) -> str:
    try:
        return subprocess.check_output(
            ["git", "-C", str(path), "rev-parse", "HEAD"], stderr=subprocess.DEVNULL, text=True
        ).strip()
    except Exception:
        return "UNKNOWN"


def dependency_versions(names=("crem", "rdkit", "easydock", "prolif", "MDAnalysis")) -> dict[str, str | None]:
    out = {}
    for name in names:
        try:
            out[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            out[name] = None
    return out


_SENSITIVE_PROVENANCE_KEY = re.compile(
    r"(?:^|[_-])(?:access|auth|authorization|credential|key|pass|password|private|secret|"
    r"signature|sig|token|jwt)(?:$|[_-])|^(?:x-amz|x-goog)-",
    re.IGNORECASE,
)
_SCP_STYLE_URL = re.compile(r"^[^/@\s]+@([^:/\s]+):(.+)\Z")
_PROVIDER_SENSITIVE_TEXT = (
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    re.compile(
        r"(?i)(?:(?<![A-Za-z0-9])|(?<=\\[nrt]))(authorization|api[_-]?key|"
        r"(?:provider[_-]?)?(?:access|refresh)[_-]?token|"
        r"(?:session|management|mutation)[_-]?(?:token|capability)|"
        r"runner[_-]?management[_-]?capability|password|passwd|secret)"
        r"(?:\s*[:=]\s*|\s+)([^\s,;'\"\)\]}]+)"
    ),
)
_COOKIE_HEADER = re.compile(
    r"(?i)(?:(?<![A-Za-z0-9])|(?<=\\[nrt]))(?:set-)?cookie\s*:\s*[^\r\n]+"
)
_PROVIDER_FILE_URL = re.compile(r"(?i)\bfile://[^\s\"'<>]+")
_PROVIDER_HOST_PATH = re.compile(r"(?<![A-Za-z0-9:/])/(?!workspace(?:/|\b))[^\s\"'<>]+")
_PROVIDER_SENSITIVE_FIELDS = frozenset({
    "authorization", "credential", "api_key", "apikey", "access_token", "accesstoken",
    "refresh_token", "refreshtoken", "password", "passwd", "private_key", "privatekey",
    "secret", "client_secret", "clientsecret", "api_token", "apitoken", "auth_token",
    "authtoken", "bearer_token", "bearertoken", "session_token", "sessiontoken",
    "management_token", "managementtoken", "mutation_capability", "mutationcapability",
    "runner_management_capability", "runnermanagementcapability",
    "provider_access_token", "provideraccesstoken", "provider_refresh_token",
    "providerrefreshtoken", "cookie", "set_cookie", "setcookie",
})


def redact_secret_text(value: str) -> str:
    """Redact recognizable credentials in free text before logging or archiving."""
    value = _COOKIE_HEADER.sub("Cookie: REDACTED", value)
    for pattern in _PROVIDER_SENSITIVE_TEXT:
        value = pattern.sub(r"\1=REDACTED" if pattern.groups == 2 else "REDACTED", value)
    return value


def redact_secret_value(value):
    """Redact credential fields and text without changing scientific file/SMILES paths."""
    if isinstance(value, dict):
        return {
            key: ("REDACTED" if re.sub(r"[^a-z0-9]", "", str(key).lower())
                  in _PROVIDER_SENSITIVE_FIELDS else redact_secret_value(item))
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_secret_value(item) for item in value]
    if isinstance(value, str):
        return redact_secret_text(value)
    return value


def _path_fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", errors="surrogatepass")).hexdigest()


def _is_sensitive_provenance_key(key: str) -> bool:
    if _SENSITIVE_PROVENANCE_KEY.search(key):
        return True
    collapsed = re.sub(r"[^a-z0-9]", "", key.lower())
    return any(marker in collapsed for marker in (
        "accesstoken", "accesskey", "apikey", "authorization", "bearertoken",
        "clientsecret", "credential", "jwt", "password", "passwd", "privatekey",
        "signature",
    ))


def _sanitize_provenance_string(value: str) -> str:
    if "://" in value:
        try:
            parsed = urlsplit(value)
            if parsed.scheme.lower() == "file":
                return f"local-file-sha256:{_path_fingerprint(value)}"
            hostname = parsed.hostname
            if hostname is None:
                return value
            host = f"[{hostname}]" if ":" in hostname and not hostname.startswith("[") else hostname
            try:
                port = parsed.port
            except ValueError:
                port = None
            netloc = f"{host}:{port}" if port is not None else host
            # Do not retain even query keys: malformed signed URLs can put secret data there.
            query = "redacted_query=1" if parsed.query else ""
            return urlunsplit((parsed.scheme, netloc, parsed.path, query, ""))
        except (TypeError, ValueError):
            return f"redacted-string-sha256:{_path_fingerprint(value)}"
    scp = _SCP_STYLE_URL.fullmatch(value)
    if scp:
        return f"ssh://{scp.group(1)}/{scp.group(2).lstrip('/')}"
    if Path(value).is_absolute() or PureWindowsPath(value).is_absolute():
        return f"local-path-sha256:{_path_fingerprint(value)}"
    return value


def sanitize_provenance(value):
    """Remove credentials and identifying local paths from JSON-like provenance."""
    if isinstance(value, dict):
        output = {}
        for key, item in value.items():
            if isinstance(key, str) and _is_sensitive_provenance_key(key):
                output[key] = "REDACTED"
            else:
                output[key] = sanitize_provenance(item)
        return output
    if isinstance(value, list):
        return [sanitize_provenance(item) for item in value]
    if isinstance(value, tuple):
        return [sanitize_provenance(item) for item in value]
    if isinstance(value, str):
        return _sanitize_provenance_string(value)
    return value


def sanitize_provider_event(value):
    """Remove credentials and host paths from a provider-emitted JSON-like event."""
    if isinstance(value, dict):
        output = {}
        for key, item in value.items():
            collapsed = re.sub(r"[^a-z0-9]", "", str(key).lower())
            if str(key).lower() in _PROVIDER_SENSITIVE_FIELDS or collapsed in _PROVIDER_SENSITIVE_FIELDS:
                output[key] = "REDACTED"
            else:
                output[key] = sanitize_provider_event(item)
        return output
    if isinstance(value, list):
        return [sanitize_provider_event(item) for item in value]
    if isinstance(value, tuple):
        return [sanitize_provider_event(item) for item in value]
    if isinstance(value, str):
        value = redact_secret_text(value)
        value = _PROVIDER_FILE_URL.sub("[REDACTED_PATH]", value)
        return _PROVIDER_HOST_PATH.sub("[REDACTED_PATH]", value)
    return value


def _parse_direct_url(raw: str | None) -> dict | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        parsed = None
    if not isinstance(parsed, dict):
        return {"unparseable": True}
    return sanitize_provenance(parsed)


def dependency_provenance(names=("crem", "rdkit", "easydock", "prolif", "MDAnalysis")) -> dict[str, dict | None]:
    """Return PEP 610 VCS/local provenance, including an exact commit for branch installs."""
    out = {}
    for name in names:
        try:
            raw = importlib.metadata.distribution(name).read_text("direct_url.json")
            out[name] = _parse_direct_url(raw)
        except importlib.metadata.PackageNotFoundError:
            out[name] = None
    return out


def environment_inventory() -> list[dict]:
    """Stable installed-distribution inventory with exact PEP 610 provenance."""
    output = []
    for dist in importlib.metadata.distributions():
        name = dist.metadata.get("Name") or "UNKNOWN"
        raw = dist.read_text("direct_url.json")
        direct_url = _parse_direct_url(raw)
        output.append({"name": name, "version": dist.version, "direct_url": direct_url})
    return sorted(output, key=lambda item: item["name"].lower())


def available_cpus() -> int:
    return len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
