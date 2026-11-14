from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import uuid
from contextlib import closing
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import Callable

from .active_site import create_active_site_input
from .config import RunConfig, resolve_seed_inputs
from .errors import ConfigurationError, StateError
from .service import AgentService, _validate_initialized_run, initialize_run
from .util import (acquire_initialization_lock, file_sha256, finalize_sqlite,
                   fsync_directory, release_initialization_lock)


RUN_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
MAX_ARTIFACT_BYTES = 16 * 1024 * 1024
_OCI_DIGEST_RE = re.compile(r".+@sha256:([0-9a-f]{64})\Z")


def _boundary_initialization_stage(_stage: str) -> None:
    """Fault-injection seam for atomic run-directory publication tests."""


def _fsync_tree(root: Path) -> None:
    for path in sorted(root.rglob("*"), reverse=True):
        if path.is_file() and not path.is_symlink():
            fd = os.open(path, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        elif path.is_dir() and not path.is_symlink():
            fsync_directory(path)
    fsync_directory(root)


def _assert_no_initialization_paths(root: Path) -> None:
    for path in root.rglob("*"):
        if path.is_file() and b".init-" in path.read_bytes():
            raise ConfigurationError(f"temporary initialization path leaked into {path.relative_to(root)}")


def validate_run_id(run_id: str) -> str:
    if not isinstance(run_id, str) or RUN_ID_RE.fullmatch(run_id) is None:
        raise ConfigurationError("run_id must match [A-Za-z0-9][A-Za-z0-9_-]{0,63}")
    return run_id


def _validate_additional_input_name(value: str) -> Path:
    if not isinstance(value, str) or not value or "\\" in value:
        raise ConfigurationError("additional input name must be a non-empty relative POSIX path")
    relative = PurePosixPath(value)
    if relative.is_absolute() or any(part in ("", ".", "..") for part in relative.parts):
        raise ConfigurationError("additional input name must not be absolute or contain traversal")
    if len(relative.parts) > 16 or len(value) > 240:
        raise ConfigurationError("additional input name is too deep or long")
    return Path(*relative.parts)


def _require_real_directory(path: Path, *, owner_uid: int | None = None,
                            require_private_mode: bool = True) -> None:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or path.is_symlink():
        raise ConfigurationError(f"service storage is not a real directory: {path}")
    if owner_uid is not None and info.st_uid != owner_uid:
        raise ConfigurationError(f"service storage has unexpected owner: {path}")
    if require_private_mode and info.st_mode & 0o022:
        raise ConfigurationError(f"service storage is writable by group/other: {path}")


def _absolute_path(path: Path) -> Path:
    path = path.expanduser()
    return path if path.is_absolute() else Path.cwd() / path


def _require_controlled_path(path: Path) -> None:
    """Reject symlinked or non-admin/service-controlled source path components."""
    path = _absolute_path(path)
    current = Path(path.anchor)
    for part in path.parts[1:-1]:
        current /= part
        info = current.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise ConfigurationError(f"input path contains a symlink/non-directory component: {current}")
        writable = info.st_mode & 0o022
        if writable and not (info.st_mode & stat.S_ISVTX):
            raise ConfigurationError(f"input parent is writable by group/other: {current}")
        if info.st_uid not in {0, os.geteuid()} and not (info.st_mode & stat.S_ISVTX):
            raise ConfigurationError(f"input parent is not controlled by root/service identity: {current}")


def _open_regular_readonly(path: Path, *, require_controlled_path: bool = True) -> tuple[int, Path, os.stat_result]:
    """Open once relative to a pinned directory FD, then validate the opened object."""
    path = _absolute_path(path)
    if require_controlled_path:
        _require_controlled_path(path)
    parent = path.parent.resolve(strict=True)
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    directory_fd = os.open(parent, directory_flags)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path.name, flags, dir_fd=directory_fd)
    except Exception:
        os.close(directory_fd)
        raise
    os.close(directory_fd)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        os.close(fd)
        raise ConfigurationError(f"input is not a regular file: {path}")
    if info.st_uid not in {0, os.geteuid()}:
        os.close(fd)
        raise ConfigurationError(f"input is not controlled by root/service identity: {path}")
    return fd, parent / path.name, info


def _hash_fd(fd: int) -> str:
    digest = hashlib.sha256()
    os.lseek(fd, 0, os.SEEK_SET)
    while chunk := os.read(fd, 8 * 1024 * 1024):
        digest.update(chunk)
    os.lseek(fd, 0, os.SEEK_SET)
    return digest.hexdigest()


def _require_immutable_regular(path: Path, administrator_uids: frozenset[int]) -> Path:
    fd, resolved, info = _open_regular_readonly(path)
    os.close(fd)
    if info.st_uid not in administrator_uids:
        raise ConfigurationError(f"canonical CReM DB is not administrator-owned: {resolved}")
    if info.st_mode & 0o222:
        raise ConfigurationError(f"canonical CReM DB must have no filesystem write bits: {resolved}")
    return resolved


def _copy_regular(source: Path, destination: Path, *, require_executable: bool = False,
                  require_controlled_path: bool = True) -> None:
    source_fd, source, info = _open_regular_readonly(
        source, require_controlled_path=require_controlled_path
    )
    if require_executable and not (info.st_mode & 0o111):
        os.close(source_fd)
        raise ConfigurationError(f"docking executable is not executable: {source}")
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        destination_fd = os.open(destination, flags, 0o600)
    except Exception:
        os.close(source_fd)
        raise
    with os.fdopen(source_fd, "rb") as src, os.fdopen(destination_fd, "wb") as dst:
        shutil.copyfileobj(src, dst, 1024 * 1024)
        dst.flush()
        os.fsync(dst.fileno())


def _executable_version(path: Path) -> str | None:
    try:
        completed = subprocess.run(
            [str(path), "--version"], capture_output=True, text=True, timeout=5,
            env={"PATH": "/usr/local/bin:/usr/bin:/bin", "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    text = (completed.stdout or completed.stderr or "").strip().replace("\x00", "")
    return text[:1024] or None


def _external_file_dependency(path: Path, *, role: str, kind: str,
                              require_immutable: bool = True) -> dict:
    fd, resolved, info = _open_regular_readonly(
        path, require_controlled_path=require_immutable
    )
    try:
        if require_immutable and info.st_mode & 0o022:
            raise ConfigurationError(f"external dependency is writable by group/other: {resolved}")
        if kind == "EXECUTABLE" and not (info.st_mode & 0o111):
            raise ConfigurationError(f"external docking program is not executable: {resolved}")
        digest = _hash_fd(fd)
    finally:
        os.close(fd)
    return {
        "role": role, "dependency_kind": kind, "resolved_reference": str(resolved),
        "sha256": digest,
        "version": (_executable_version(resolved) or "UNAVAILABLE") if kind == "EXECUTABLE" else None,
        "metadata": {"mode": stat.S_IMODE(info.st_mode), "owner_uid": info.st_uid},
    }


class RunStore:
    """Resolve logical run IDs into service-owned storage without accepting DB paths.

    ``strict_external_inputs=False`` and ``manage_permissions=False`` are only for the
    same-user Bubblewrap launcher: it safely copies/pins host inputs first and then
    removes their host paths from the model's namespace. The two-identity production
    service keeps both defaults enabled.
    """

    def __init__(self, root: Path | str, exports_root: Path | str | None = None,
                 *, enforce_owner: bool = True, exports_gid: int | None = None,
                 administrator_input_uids: set[int] | None = None,
                 strict_external_inputs: bool = True,
                 manage_permissions: bool = True):
        requested_root = Path(root).expanduser()
        if requested_root.is_symlink():
            raise ConfigurationError("run storage root may not be a symlink")
        self.root = requested_root.resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if manage_permissions:
            os.chmod(self.root, 0o700)
        self.owner_uid = os.geteuid() if enforce_owner else None
        self.require_private_mode = manage_permissions
        _require_real_directory(
            self.root, owner_uid=self.owner_uid, require_private_mode=self.require_private_mode
        )
        requested_exports = Path(exports_root).expanduser() if exports_root else self.root.parent / "exports"
        if requested_exports.is_symlink():
            raise ConfigurationError("snapshot export root may not be a symlink")
        self.exports_root = requested_exports.resolve()
        self.exports_root.mkdir(mode=0o750, parents=True, exist_ok=True)
        if manage_permissions:
            os.chmod(self.exports_root, 0o750)
        if exports_gid is not None:
            if not manage_permissions:
                raise ConfigurationError("exports_gid requires managed service permissions")
            os.chown(self.exports_root, -1, exports_gid)
        self.exports_gid = exports_gid
        _require_real_directory(
            self.exports_root, owner_uid=self.owner_uid,
            require_private_mode=self.require_private_mode,
        )
        self.administrator_input_uids = frozenset(
            {0} if administrator_input_uids is None else administrator_input_uids
        )
        if not self.administrator_input_uids:
            raise ConfigurationError("at least one administrator input owner UID is required")
        self.strict_external_inputs = strict_external_inputs

    def run_dir(self, run_id: str, *, require_exists: bool = True) -> Path:
        path = self.root / validate_run_id(run_id)
        if require_exists:
            _require_real_directory(
                path, owner_uid=self.owner_uid,
                require_private_mode=self.require_private_mode,
            )
        return path

    def db_path(self, run_id: str) -> Path:
        path = self.run_dir(run_id) / "run.sqlite"
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or path.is_symlink():
            raise StateError(f"authoritative database is not a regular service-owned file for run {run_id}")
        if self.owner_uid is not None and info.st_uid != self.owner_uid:
            raise StateError(f"authoritative database has unexpected owner for run {run_id}")
        if info.st_mode & 0o022:
            raise StateError(f"authoritative database is writable by group/other for run {run_id}")
        return path

    def create_run_layout(self, run_id: str) -> Path:
        path = self.run_dir(run_id, require_exists=False)
        path.mkdir(mode=0o700)
        self._create_layout(path)
        return path

    @staticmethod
    def _create_layout(path: Path) -> None:
        for name in ("inputs", "metadata", "artifacts", "provider-history"):
            (path / name).mkdir(mode=0o700)

    def initialize(self, run_id: str, config: RunConfig, input_seeds: Path | None = None,
                   additional_inputs: dict[str, Path] | None = None, *,
                   isolation_mode: str = "unix-service",
                   isolation_metadata: dict | None = None,
                   active_site_margin_angstrom: float | None = None,
                   prepare_private_run: Callable[[Path], None] | None = None) -> dict:
        """Trusted administrator entry point; it is deliberately not an RPC method."""
        input_seeds = resolve_seed_inputs(config, input_seeds)
        run_id = validate_run_id(run_id)
        if isolation_mode not in {"unix-service", "same-user-bubblewrap"}:
            raise ConfigurationError("unknown run isolation mode")
        try:
            json.dumps(isolation_metadata or {}, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ConfigurationError("isolation metadata must be valid JSON") from exc
        final_dir = self.run_dir(run_id, require_exists=False)
        if final_dir.exists():
            raise ConfigurationError(f"run already exists: {run_id}")
        lock = self.root / f".init-{run_id}.lock"
        lock_fd = acquire_initialization_lock(lock)
        staging: Path | None = None
        published = False
        try:
            staging = Path(tempfile.mkdtemp(prefix=f".init-{run_id}-", dir=self.root))
            os.chmod(staging, 0o700)
            self._create_layout(staging)
            # A dead initializer may leave hidden staging directories. They are
            # never addressable as run IDs and are safe to remove under this lock.
            for stale in self.root.glob(f".init-{run_id}-*"):
                if stale != staging and stale.is_dir() and not stale.is_symlink():
                    shutil.rmtree(stale)
            _boundary_initialization_stage("after_layout")
            inputs = staging / "inputs"
            receptor = None
            if config.receptor:
                receptor = inputs / "receptor"
                _copy_regular(
                    config.receptor, receptor,
                    require_controlled_path=self.strict_external_inputs,
                )
                _boundary_initialization_stage("after_receptor")
            docking_config = None
            external_dependencies: list[dict] = []
            if config.docking_config:
                docking_config = inputs / "docking-config.yml"
                external_dependencies.extend(self._archive_docking_config(
                    config.docking_config, docking_config, inputs, config.docking_backend,
                    require_immutable_external=self.strict_external_inputs,
                ))
                _boundary_initialization_stage("after_docking_config")
            seeds = None
            if input_seeds:
                suffix = input_seeds.suffix.lower()
                seeds = inputs / f"input-seeds{suffix}"
                _copy_regular(
                    input_seeds, seeds,
                    require_controlled_path=self.strict_external_inputs,
                )
                _boundary_initialization_stage("after_seed_archive")
            seed_smiles = None
            if config.input_seed_smiles is not None:
                if input_seeds is not None and input_seeds.suffix.lower() not in {".sdf", ".mol"}:
                    seed_smiles = seeds
                else:
                    seed_smiles = inputs / "input-seed-smiles.smi"
                    _copy_regular(config.input_seed_smiles, seed_smiles,
                                  require_controlled_path=self.strict_external_inputs)
            if self.strict_external_inputs:
                crem_db = _require_immutable_regular(config.crem_db, self.administrator_input_uids)
            else:
                fd, crem_db, _info = _open_regular_readonly(
                    config.crem_db, require_controlled_path=False
                )
                os.close(fd)
            protonation = config.protonation
            if protonation and Path(protonation).suffix.lower() == ".sif":
                dependency = _external_file_dependency(
                    Path(protonation), role="protonation:container", kind="IMMUTABLE_FILE",
                    require_immutable=self.strict_external_inputs,
                )
                external_dependencies.append(dependency)
                protonation = dependency["resolved_reference"]
            extra_manifest = []
            for logical_name, source in sorted((additional_inputs or {}).items()):
                relative = _validate_additional_input_name(logical_name)
                target = inputs / "analysis" / relative
                _copy_regular(
                    source, target,
                    require_controlled_path=self.strict_external_inputs,
                )
                extra_manifest.append({
                    "logical_name": relative.as_posix(),
                    "sandbox_path": f"/workspace/inputs/analysis/{relative.as_posix()}",
                    "sha256": file_sha256(target),
                })
                _boundary_initialization_stage(f"after_additional_input:{relative.as_posix()}")
            active_site = None
            if active_site_margin_angstrom is not None:
                protein_h = inputs / "analysis" / "protein_h.pdb"
                active_site_path = inputs / "analysis" / "active_site.pdb"
                active_site = create_active_site_input(
                    protein_h if protein_h.is_file() else None,
                    docking_config,
                    inputs,
                    active_site_path,
                    active_site_margin_angstrom,
                )
                if active_site["status"] == "CREATED":
                    digest = file_sha256(active_site_path)
                    active_site["sha256"] = digest
                    extra_manifest.append({
                        "logical_name": "active_site.pdb",
                        "sandbox_path": "/workspace/inputs/analysis/active_site.pdb",
                        "sha256": digest,
                        "generated": True,
                    })
                _boundary_initialization_stage("after_active_site_derivation")
            owned = replace(config, output_db=staging / "run.sqlite", crem_db=crem_db,
                            receptor=receptor, docking_config=docking_config, protonation=protonation,
                            input_seed_smiles=seed_smiles,
                            seed_poses=seeds if seeds is not None and seeds.suffix.lower() in {".sdf", ".mol"} else None)
            result = initialize_run(
                owned, seeds, external_dependencies=external_dependencies, run_root=staging
            )
            _boundary_initialization_stage("after_database")
            os.chmod(owned.output_db, 0o600)
            finalize_sqlite(owned.output_db)
            manifest = {
                "run_id": run_id, "database": "run.sqlite",
                "isolation_mode": isolation_mode,
                "isolation_metadata": isolation_metadata or {},
                "analysis_inputs": extra_manifest,
            }
            if active_site is not None:
                manifest["active_site"] = active_site
            (staging / "metadata" / "boundary.json").write_text(
                json.dumps(manifest, sort_keys=True) + "\n", encoding="utf-8"
            )
            os.chmod(staging / "metadata" / "boundary.json", 0o600)
            _boundary_initialization_stage("after_boundary_metadata")
            _validate_initialized_run(owned.output_db)
            _assert_no_initialization_paths(staging)
            if prepare_private_run is not None:
                prepare_private_run(staging)
            _fsync_tree(staging)
            if final_dir.exists():
                raise ConfigurationError(f"run appeared concurrently during initialization: {run_id}")
            _boundary_initialization_stage("before_directory_publish")
            os.replace(staging, final_dir)
            published = True
            fsync_directory(self.root)
            _validate_initialized_run(final_dir / "run.sqlite")
            _assert_no_initialization_paths(final_dir)
            return {**result, "run_id": run_id}
        except Exception:
            cleanup = final_dir if published else staging
            if cleanup is not None and cleanup.exists() and cleanup.is_dir() and not cleanup.is_symlink():
                shutil.rmtree(cleanup)
                fsync_directory(self.root)
            raise
        finally:
            release_initialization_lock(lock, lock_fd)

    @staticmethod
    def _archive_docking_config(source: Path, destination: Path, inputs: Path,
                                backend: str, *, require_immutable_external: bool = True) -> list[dict]:
        dependencies: list[dict] = []
        backend = backend.lower()
        try:
            import yaml
            fd, source, _info = _open_regular_readonly(
                source, require_controlled_path=require_immutable_external
            )
            with os.fdopen(fd, "r", encoding="utf-8") as stream:
                parsed = yaml.safe_load(stream) or {}
        except Exception as exc:
            raise ConfigurationError(f"cannot archive docking configuration: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ConfigurationError("docking configuration must contain a YAML mapping")
        for key in ("protein", "protein_setup"):
            value = parsed.get(key)
            if value:
                referenced = Path(value)
                if not referenced.is_absolute():
                    referenced = source.parent / referenced
                target = inputs / f"docking-{key}{referenced.suffix}"
                _copy_regular(
                    referenced, target,
                    require_controlled_path=require_immutable_external,
                )
                parsed[key] = target.name
                _boundary_initialization_stage(f"archive:docking:{key}")

        script = parsed.get("script_file")
        if isinstance(script, str):
            command = shlex.split(script)
            if not command:
                raise ConfigurationError("docking script_file may not be empty")
            if len(command) != 1:
                raise ConfigurationError("docking script_file must identify one executable or container, without shell arguments")
            first = command[0]
            if backend == "server" and not Path(first).suffix.lower() == ".sif":
                if len(command) != 1 or _OCI_DIGEST_RE.fullmatch(first) is None:
                    raise ConfigurationError(
                        "server docking image must be a bare OCI reference pinned by @sha256, "
                        "or an administrator-controlled .sif file"
                    )
                digest = _OCI_DIGEST_RE.fullmatch(first).group(1)
                dependencies.append({
                    "role": "docking_config:script_file", "dependency_kind": "OCI_IMAGE",
                    "resolved_reference": first, "sha256": digest, "version": None,
                    "metadata": {"pin": "oci_digest"},
                })
            else:
                candidate = Path(first).expanduser()
                local_candidate = candidate if candidate.is_absolute() else source.parent / candidate
                if candidate.is_absolute() or "/" in first or local_candidate.is_file():
                    referenced = local_candidate
                    try:
                        is_staged = referenced.resolve(strict=True).is_relative_to(source.parent)
                    except (FileNotFoundError, RuntimeError):
                        is_staged = False
                    if is_staged:
                        target = inputs / f"docking-script{referenced.suffix}"
                        _copy_regular(
                            referenced, target,
                            require_executable=referenced.suffix.lower() != ".sif",
                            require_controlled_path=require_immutable_external,
                        )
                        os.chmod(target, 0o500)
                        command[0] = target.name
                        _boundary_initialization_stage("archive:docking:script_file")
                    else:
                        dependency = _external_file_dependency(
                            referenced, role="docking_config:script_file",
                            kind="IMMUTABLE_FILE" if referenced.suffix.lower() == ".sif" else "EXECUTABLE",
                            require_immutable=require_immutable_external,
                        )
                        dependencies.append(dependency)
                        command[0] = dependency["resolved_reference"]
                else:
                    resolved = shutil.which(first)
                    if resolved is None:
                        raise ConfigurationError(f"docking executable is not available on PATH: {first}")
                    dependency = _external_file_dependency(
                        Path(resolved).resolve(strict=True), role="docking_config:script_file",
                        kind="EXECUTABLE",
                        require_immutable=require_immutable_external,
                    )
                    dependencies.append(dependency)
                    command[0] = dependency["resolved_reference"]
                parsed["script_file"] = shlex.join(command)

        if backend == "generic":
            if parsed.get("env") not in (None, ""):
                raise ConfigurationError(
                    "generic docking env is not accepted in isolated mode; install it in the pinned service environment"
                )
            program_args = parsed.get("program_args") or {}
            if not isinstance(program_args, dict):
                raise ConfigurationError("generic docking program_args must be a mapping")
            for index, (key, value) in enumerate(list(program_args.items())):
                if not isinstance(value, str):
                    continue
                candidate = Path(value).expanduser()
                referenced = candidate if candidate.is_absolute() else source.parent / candidate
                if candidate.is_absolute() and not referenced.is_file():
                    raise ConfigurationError(f"generic docking input does not exist: {referenced}")
                if not referenced.is_file():
                    continue
                target = inputs / f"docking-arg-{index}{referenced.suffix}"
                _copy_regular(
                    referenced, target,
                    require_controlled_path=require_immutable_external,
                )
                program_args[key] = target.name
                _boundary_initialization_stage(f"archive:docking:program_arg:{key}")

        if backend == "server":
            if parsed.get("server_cwd") not in (None, ""):
                raise ConfigurationError(
                    "server_cwd is not accepted in isolated mode because a mutable directory cannot be frozen"
                )
            counter = [0]

            def archive_server_values(value):
                if isinstance(value, dict):
                    return {key: archive_server_values(item) for key, item in value.items()}
                if isinstance(value, list):
                    return [archive_server_values(item) for item in value]
                if not isinstance(value, str):
                    return value
                candidate = Path(value).expanduser()
                referenced = candidate if candidate.is_absolute() else source.parent / candidate
                if referenced.is_dir():
                    raise ConfigurationError(
                        f"server docking dependency is a mutable directory and cannot be frozen: {referenced}"
                    )
                if referenced.is_file():
                    target = inputs / f"docking-server-input-{counter[0]}{referenced.suffix}"
                    counter[0] += 1
                    _copy_regular(
                        referenced, target,
                        require_controlled_path=require_immutable_external,
                    )
                    _boundary_initialization_stage(
                        f"archive:docking:server_input:{counter[0] - 1}"
                    )
                    return target.name
                if candidate.is_absolute():
                    raise ConfigurationError(f"server docking dependency does not exist: {referenced}")
                return value

            if isinstance(parsed.get("init_server"), dict):
                parsed["init_server"] = archive_server_values(parsed["init_server"])
            else:
                control = {
                    "script_file", "server_cwd", "score_mode", "startup_timeout",
                    "request_timeout", "boron_replacement", "ligand_in_format",
                    "ligand_out_format", "info_server", "init_server",
                }
                for key in sorted(set(parsed) - control):
                    parsed[key] = archive_server_values(parsed[key])

        data = yaml.safe_dump(parsed, sort_keys=True).encode("utf-8")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(destination, flags, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        return dependencies

    def import_artifact(self, service: AgentService, payload: dict) -> dict:
        unknown = set(payload) - {"logical_name", "artifact_type", "content_base64", "sha256", "metadata"}
        if unknown:
            raise ConfigurationError(f"unknown artifact fields: {sorted(unknown)}")
        logical_name = payload.get("logical_name")
        artifact_type = payload.get("artifact_type", "CUSTOM_ANALYSIS")
        encoded = payload.get("content_base64")
        if not isinstance(payload.get("metadata", {}), dict):
            raise ConfigurationError("artifact metadata must be a JSON object")
        try:
            json.dumps(payload.get("metadata", {}), allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ConfigurationError(f"artifact metadata contains invalid JSON: {exc}") from exc
        if not isinstance(encoded, str):
            raise ConfigurationError("content_base64 is required")
        if len(encoded) > ((MAX_ARTIFACT_BYTES + 2) // 3) * 4 + 4:
            raise ConfigurationError("encoded artifact exceeds the 16 MiB limit")
        try:
            content = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ConfigurationError("artifact is not valid base64") from exc
        if len(content) > MAX_ARTIFACT_BYTES:
            raise ConfigurationError("artifact exceeds the 16 MiB limit")
        artifact_id = uuid.uuid4().hex
        relative = Path("artifacts") / artifact_id
        destination = service.db_path.parent / relative
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(destination, flags, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        digest = hashlib.sha256(content).hexdigest()
        expected = payload.get("sha256")
        if expected is not None and expected != digest:
            destination.unlink()
            raise ConfigurationError("artifact sha256 does not match uploaded bytes")
        try:
            return service.record_imported_artifact(
                artifact_id=artifact_id, logical_name=logical_name, artifact_type=artifact_type,
                sha256=digest, size_bytes=len(content), relative_path=relative.as_posix(),
                metadata=payload.get("metadata", {}),
            )
        except Exception:
            destination.unlink(missing_ok=True)
            raise

    def export_snapshot(self, run_id: str) -> dict:
        db_path = self.db_path(run_id)
        # One replaceable export per run prevents repeated snapshot requests from
        # growing service storage without bound.
        export_id = f"{run_id}-readonly.sqlite"
        fd, temporary = tempfile.mkstemp(prefix=".snapshot-", dir=self.exports_root)
        os.close(fd)
        try:
            uri = db_path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True)) as source, closing(sqlite3.connect(temporary)) as target:
                source.backup(target)
            final = self.exports_root / export_id
            os.replace(temporary, final)
            os.chmod(final, 0o440)
            if self.exports_gid is not None:
                os.chown(final, -1, self.exports_gid)
        except Exception:
            Path(temporary).unlink(missing_ok=True)
            raise
        return {"snapshot_id": export_id, "path": str(final), "authoritative": False,
                "sha256": file_sha256(final)}
