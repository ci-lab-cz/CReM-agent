from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path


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
