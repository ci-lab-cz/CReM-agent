from __future__ import annotations

import fcntl
import hashlib
import importlib.metadata
import json
import os
import sqlite3
import stat
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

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
    with sqlite3.connect(path) as conn:
        busy, log_frames, checkpointed = conn.execute(
            "PRAGMA wal_checkpoint(TRUNCATE)"
        ).fetchone()
        if busy or log_frames != checkpointed:
            raise ConfigurationError("SQLite WAL could not be fully checkpointed for publication")
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(path) + suffix)
        if sidecar.exists():
            sidecar.unlink()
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
        files = [root / "pyproject.toml", *(root / "src").rglob("*.py")]
    else:
        # Installed wheels/venvs do not retain the repository's src/ layout.
        files = list(root.rglob("*.py"))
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


def dependency_provenance(names=("crem", "rdkit", "easydock", "prolif", "MDAnalysis")) -> dict[str, dict | None]:
    """Return PEP 610 VCS/local provenance, including an exact commit for branch installs."""
    out = {}
    for name in names:
        try:
            raw = importlib.metadata.distribution(name).read_text("direct_url.json")
            out[name] = json.loads(raw) if raw else None
        except (importlib.metadata.PackageNotFoundError, json.JSONDecodeError):
            out[name] = None
    return out


def environment_inventory() -> list[dict]:
    """Stable installed-distribution inventory with exact PEP 610 provenance."""
    output = []
    for dist in importlib.metadata.distributions():
        name = dist.metadata.get("Name") or "UNKNOWN"
        raw = dist.read_text("direct_url.json")
        try:
            direct_url = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            direct_url = {"unparseable": raw}
        output.append({"name": name, "version": dist.version, "direct_url": direct_url})
    return sorted(output, key=lambda item: item["name"].lower())


def available_cpus() -> int:
    return len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
