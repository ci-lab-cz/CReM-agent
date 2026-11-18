from __future__ import annotations

import errno
import json
import hashlib
import logging
import math
import multiprocessing
import os
import re
import secrets
import signal
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import traceback
import venv
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import urlsplit

from .autonomous import (
    AutonomousConfig,
    subscription_status_command,
    validate_subscription_status,
)
from .boundary import RunStore, validate_run_id
from .config import RunConfig, resolve_seed_inputs
from .errors import (ConfigurationError, DatabaseCorruptionError, DatabasePolicyError,
                     ProviderPermissionError, StateError)
from .rpc import call as rpc_call
from .server import AgentRPCServer
from .service import AgentService
from .util import file_sha256, redact_secret_text, utcnow


SANDBOX_ROOT = Path("/workspace")
ISOLATION_POLICY_VERSION = 3
LOGGER = logging.getLogger(__name__)


class _SubscriptionPreflightError(ConfigurationError):
    """A provider ran, but its selected subscription credential was not accepted."""


class _MissingSubscriptionCredential(ConfigurationError):
    """An approved credential file is absent, rather than unsafe or unreadable."""


_PROXY_ENV_NAMES = (
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
)
_PRIVATE_DIRECTORY_REMOVE_ATTEMPTS = 10
_PRIVATE_DIRECTORY_REMOVE_DELAY_SECONDS = 0.05

_PROGRESS_TASKS = {
    "query_seed_fragments": "inspect seed pool",
    "select_crem_seeds": "select seeds",
    "dock_seeds": "dock seeds",
    "start_iteration": "start iteration",
    "query_compatible_fragments": "search compatible fragments",
    "apply_crem_operation": "generate candidates",
    "apply_multistep_path": "generate multistep candidate",
    "record_shortlist": "record shortlist",
    "submit_for_docking": "submit candidate",
    "reject_candidate_token": "reject candidate",
    "dock_pending": "dock candidate batch",
    "analyze_interactions": "analyze interactions",
    "get_interaction_details": "inspect interaction details",
    "record_custom_analysis": "record analysis",
    "finish_iteration": "finish iteration",
    "record_agent_state": "finish iteration",
    "stop_run": "stop run",
}


@dataclass(frozen=True)
class IsolatedRunConfig:
    run_id: str
    workspace_root: Path
    state_root: Path
    run_config: RunConfig
    agent: str
    model: str
    effort: str | None = None
    scientific_inputs: dict[str, Path] | None = None
    active_site_margin_angstrom: float = 5.0
    input_seeds: Path | None = None
    bwrap_executable: Path | None = None
    agent_credentials_file: Path | None = None
    claude_oauth_token_file: Path | None = None
    max_agent_turns: int = 0
    max_stalled_turns: int = 3
    rollover_context_tokens: int = 0
    rollover_provider_requests: int = 0
    claude_tools: str = "Bash,Read,Write"

    def validate(self) -> None:
        if self.claude_oauth_token_file is not None and (
            self.agent != 'claude' or self.agent_credentials_file is not None
        ):
            raise ConfigurationError('Claude token file requires --agent claude and cannot be combined with --agent-credentials-file')
        if self.claude_oauth_token_file is not None:
            from .claude_auth import token_tool_permissions
            token_tool_permissions(self.claude_tools)
            source = self.claude_oauth_token_file.expanduser().resolve()
            inputs = [*(self.scientific_inputs or {}).values(), self.input_seeds,
                      self.run_config.seed_poses, self.run_config.input_seed_smiles,
                      self.run_config.docking_config, self.run_config.receptor]
            if isinstance(self.run_config.protonation, (str, Path)):
                inputs.append(Path(self.run_config.protonation))
            if any(value is not None and Path(value).expanduser().resolve() == source for value in inputs):
                raise ConfigurationError('Claude token source cannot also be a scientific input')
        validate_run_id(self.run_id)
        self.run_config.validate()
        AutonomousConfig(
            run_id=self.run_id, agent=self.agent, model=self.model, effort=self.effort,
            analysis_prefix=Path(sys.prefix),
            max_agent_turns=self.max_agent_turns,
            max_stalled_turns=self.max_stalled_turns,
            rollover_context_tokens=self.rollover_context_tokens,
            rollover_provider_requests=self.rollover_provider_requests,
            claude_tools=self.claude_tools,
        ).validate()
        if not self.model.strip():
            raise ConfigurationError("isolated-run requires an explicit model")
        if (self.run_config.agent_provider, self.run_config.agent_model) != (self.agent, self.model):
            raise ConfigurationError("isolated agent/model must match the immutable run configuration")
        protein_h = (self.scientific_inputs or {}).get("protein_h.pdb")
        if protein_h is not None and not protein_h.is_file():
            raise ConfigurationError(f"hydrogenated protein PDB does not exist: {protein_h}")
        if protein_h is not None and protein_h.suffix.lower() != ".pdb":
            raise ConfigurationError("--protein-h must reference a .pdb file")
        if "active_site.pdb" in (self.scientific_inputs or {}):
            raise ConfigurationError("active_site.pdb is reserved for the generated analysis input")
        if (
            isinstance(self.active_site_margin_angstrom, bool)
            or not isinstance(self.active_site_margin_angstrom, (int, float))
            or not math.isfinite(self.active_site_margin_angstrom)
            or not 0 <= self.active_site_margin_angstrom <= 50
        ):
            raise ConfigurationError("active-site margin must be between 0 and 50 angstrom")
        workspace = self.workspace_root.expanduser().resolve()
        state = self.state_root.expanduser().resolve()
        if workspace == state or workspace.is_relative_to(state) or state.is_relative_to(workspace):
            raise ConfigurationError("workspace_root and state_root must not overlap")
        for name in _PROXY_ENV_NAMES:
            value = os.environ.get(name)
            if value and name.lower() != "no_proxy" and urlsplit(value).username is not None:
                raise ConfigurationError(
                    f"credential-bearing {name} cannot be exposed to the autonomous sandbox"
                )


@dataclass(frozen=True)
class ProviderRuntime:
    mount_source: Path
    mount_target: str
    sandbox_executable: str
    kind: str
    additional_mounts: tuple[tuple[Path, str], ...] = ()


_PROVIDER_PACKAGE_NAMES = {
    "codex": "@openai/codex",
    "claude": "@anthropic-ai/claude-code",
}


def _read_package_manifest(root: Path, expected_name: str) -> dict:
    manifest = root / "package.json"
    if manifest.is_symlink():
        raise ConfigurationError(f"provider package manifest is a symlink: {expected_name}")
    try:
        metadata = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError) as exc:
        raise ConfigurationError(f"provider package manifest is invalid: {expected_name}") from exc
    if not isinstance(metadata, dict) or metadata.get("name") != expected_name:
        raise ConfigurationError(f"provider package identity differs: {expected_name}")
    return metadata


def _provider_package_mounts(root: Path, package_name: str) -> tuple[tuple[Path, str], ...]:
    node_modules = next((parent for parent in root.parents if parent.name == "node_modules"), None)
    if node_modules is None:
        raise ConfigurationError("recognized provider package is not installed below node_modules")
    install_root = node_modules.resolve(strict=True)
    base_target = Path("/workspace/tool/provider-runtime/node_modules")
    main_target = base_target / Path(package_name)
    pending = [(root, main_target, package_name)]
    mounts: dict[str, Path] = {}
    while pending:
        source, target, expected_name = pending.pop()
        target_text = target.as_posix()
        source = source.resolve(strict=True)
        if not source.is_relative_to(install_root):
            raise ConfigurationError("provider dependency resolves outside its installation root")
        previous = mounts.get(target_text)
        if previous is not None:
            if previous != source:
                raise ConfigurationError("provider dependency layout contains a mount collision")
            continue
        if len(mounts) >= 128:
            raise ConfigurationError("provider runtime dependency closure is unexpectedly large")
        metadata = _read_package_manifest(source, expected_name)
        mounts[target_text] = source
        required_dependencies = metadata.get("dependencies", {})
        optional_dependencies = metadata.get("optionalDependencies", {})
        for field in ("dependencies", "optionalDependencies"):
            values = metadata.get(field, {})
            if values is not None and not isinstance(values, dict):
                raise ConfigurationError(f"provider package {field} is invalid: {expected_name}")
        dependencies = set((required_dependencies or {}).keys())
        dependencies.update((optional_dependencies or {}).keys())
        for dependency in sorted(dependencies, reverse=True):
            if not isinstance(dependency, str) or not dependency:
                raise ConfigurationError("provider package dependency name is invalid")
            relative = Path(dependency)
            if relative.is_absolute() or any(part in ("", ".", "..") for part in relative.parts):
                raise ConfigurationError("provider package dependency name contains traversal")
            nested = source / "node_modules" / relative
            hoisted = node_modules / relative
            if (nested / "package.json").is_file():
                pending.append((nested, target / "node_modules" / relative, dependency))
            elif (hoisted / "package.json").is_file():
                pending.append((hoisted, base_target / relative, dependency))
            elif dependency in (required_dependencies or {}):
                raise ConfigurationError(f"provider runtime dependency is missing: {dependency}")
    main = (mounts.pop(main_target.as_posix()), main_target.as_posix())
    return (main, *((source, target) for target, source in sorted(mounts.items())))


def discover_provider_runtime(agent: str, executable: Path) -> ProviderRuntime:
    """Describe a narrow provider mount, rejecting unknown wrapper layouts."""
    resolved = executable.resolve(strict=True)
    try:
        with resolved.open("rb") as stream:
            prefix = stream.read(4096)
    except OSError as exc:
        raise ConfigurationError(f"could not inspect {agent.title()} CLI runtime") from exc
    if prefix.startswith(b"\x7fELF"):
        return ProviderRuntime(
            resolved, f"/workspace/tool/provider/{agent}",
            f"/workspace/tool/provider/{agent}", "native-executable",
        )
    if not prefix.startswith(b"#!"):
        raise ConfigurationError(
            f"{agent.title()} CLI is neither a native executable nor a recognized package wrapper"
        )

    expected_name = _PROVIDER_PACKAGE_NAMES.get(agent)
    current = resolved.parent
    for _depth in range(8):
        manifest = current / "package.json"
        if manifest.is_file() and not manifest.is_symlink():
            try:
                metadata = json.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, TypeError) as exc:
                raise ConfigurationError(f"{agent.title()} package manifest is invalid") from exc
            if metadata.get("name") == expected_name:
                root = current.resolve(strict=True)
                if root in {Path("/"), Path.home().resolve(), Path(sys.prefix).resolve()}:
                    raise ConfigurationError(f"refusing broad {agent.title()} runtime mount")
                relative = resolved.relative_to(root)
                mounts = _provider_package_mounts(root, expected_name)
                target = f"/workspace/tool/provider-runtime/node_modules/{expected_name}"
                return ProviderRuntime(
                    mounts[0][0], mounts[0][1], f"{target}/{relative.as_posix()}",
                    "node-package", mounts[1:],
                )
        parent = current.parent
        if parent == current or current == Path.home():
            break
        current = parent
    raise ConfigurationError(
        f"{agent.title()} CLI uses an unrecognized script/wrapper layout; refusing a broad runtime mount"
    )


def _regular_executable(configured: Path | None, name: str) -> Path:
    candidate = configured
    if candidate is None and name == "bwrap":
        candidate = next(
            (item for item in (Path(sys.prefix) / "bin" / "bwrap", Path("/usr/bin/bwrap"),
                               Path("/bin/bwrap")) if item.is_file()),
            None,
        )
    if candidate is None:
        candidate = Path(found) if (found := shutil.which(name)) else None
    if candidate is None:
        raise ConfigurationError(f"required executable was not found: {name}")
    resolved = candidate.expanduser().resolve(strict=True)
    info = resolved.stat()
    if not stat.S_ISREG(info.st_mode) or not os.access(resolved, os.X_OK):
        raise ConfigurationError(f"required executable is not an executable regular file: {name}")
    return resolved


def preflight_bwrap(executable: Path) -> None:
    command = [
        str(executable), "--die-with-parent", "--new-session", "--unshare-user",
        "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--ro-bind", "/", "/",
        "--", "/bin/true",
    ]
    try:
        completed = subprocess.run(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            timeout=15, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ConfigurationError("Bubblewrap user-namespace preflight could not run") from exc
    if completed.returncode != 0:
        detail = " ".join((completed.stderr or completed.stdout or "").split())[:500]
        raise ConfigurationError(
            "Bubblewrap/unprivileged user namespaces are unavailable"
            + (f": {detail}" if detail else "")
        )


def _ensure_directory(path: Path) -> Path:
    path = path.expanduser()
    if path.is_symlink():
        raise ConfigurationError(f"isolated-run directory may not be a symlink: {path}")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    resolved = path.resolve(strict=True)
    if not resolved.is_dir():
        raise ConfigurationError(f"isolated-run path is not a directory: {path}")
    return resolved


def _remove_private_directory(path: Path) -> None:
    """Remove a private directory despite short-lived network-filesystem races."""
    for attempt in range(_PRIVATE_DIRECTORY_REMOVE_ATTEMPTS):
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            if not path.exists():
                return
            if attempt + 1 == _PRIVATE_DIRECTORY_REMOVE_ATTEMPTS:
                raise
            LOGGER.warning(
                "private directory cleanup raced with a disappearing child; "
                "retrying path=%s attempt=%d/%d",
                path, attempt + 1, _PRIVATE_DIRECTORY_REMOVE_ATTEMPTS,
            )
            time.sleep(_PRIVATE_DIRECTORY_REMOVE_DELAY_SECONDS * (attempt + 1))
        except OSError as exc:
            retryable = exc.errno in {errno.EBUSY, errno.ENOTEMPTY}
            if not retryable or attempt + 1 == _PRIVATE_DIRECTORY_REMOVE_ATTEMPTS:
                raise
            LOGGER.warning(
                "private directory cleanup temporarily failed; retrying path=%s "
                "errno=%s attempt=%d/%d",
                path, exc.errno, attempt + 1, _PRIVATE_DIRECTORY_REMOVE_ATTEMPTS,
            )
            time.sleep(_PRIVATE_DIRECTORY_REMOVE_DELAY_SECONDS * (attempt + 1))


def _reset_private_directory(path: Path) -> Path:
    if path.is_symlink():
        raise ConfigurationError(f"isolated private directory may not be a symlink: {path}")
    if path.exists():
        if not path.is_dir():
            raise ConfigurationError(f"isolated private path is not a directory: {path}")
        _remove_private_directory(path)
    return _ensure_directory(path)


def _copy_auth_file(source: Path, destination: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    if destination.name in {"", ".", ".."}:
        raise ConfigurationError("provider subscription destination name is invalid")
    temporary_name = f".{destination.name}.{os.getpid()}.{time.time_ns()}"
    completed = False
    source_fd = -1
    destination_directory_fd = -1
    try:
        try:
            source_fd = os.open(source, flags)
        except FileNotFoundError as exc:
            raise _MissingSubscriptionCredential("selected provider subscription state was not found") from exc
        info = os.fstat(source_fd)
        if not stat.S_ISREG(info.st_mode):
            raise ConfigurationError("selected provider subscription state is not a regular file")
        directory_flags = (
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        )
        destination_directory_fd = os.open(destination.parent, directory_flags)
        destination_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        destination_fd = os.open(temporary_name, destination_flags, 0o600,
                                 dir_fd=destination_directory_fd)
        os.fchmod(destination_fd, 0o600)
        with os.fdopen(source_fd, "rb") as src, os.fdopen(destination_fd, "wb") as dst:
            source_fd = -1
            shutil.copyfileobj(src, dst, 1024 * 1024)
            dst.flush()
            os.fsync(dst.fileno())
        os.replace(
            temporary_name, destination.name,
            src_dir_fd=destination_directory_fd, dst_dir_fd=destination_directory_fd,
        )
        os.fsync(destination_directory_fd)
        completed = True
    finally:
        if source_fd >= 0:
            os.close(source_fd)
        if not completed and destination_directory_fd >= 0:
            try:
                os.unlink(temporary_name, dir_fd=destination_directory_fd)
            except FileNotFoundError:
                pass
        if destination_directory_fd >= 0:
            os.close(destination_directory_fd)


def _prepare_provider_directory(path: Path) -> None:
    if path.is_symlink():
        path.unlink()
    elif path.exists() and not path.is_dir():
        raise ConfigurationError("provider state path must be a directory")
    path.mkdir(mode=0o700, exist_ok=True)


def prepare_provider_home(agent: str, destination: Path, *,
                          credential_source_home: Path | None = None,
                          credential_source_file: Path | None = None,
                          token_auth: bool = False) -> None:
    if agent not in {"claude", "codex"}:
        raise ConfigurationError("provider home requires Claude or Codex")
    if destination.parent.is_symlink() or not destination.parent.is_dir():
        raise ConfigurationError("provider-home parent must be a real directory")
    if destination.exists() or destination.is_symlink():
        raise ConfigurationError("a new run requires a fresh provider home")
    if credential_source_home is not None and credential_source_file is not None:
        raise ConfigurationError("specify only one provider credential source")
    source_home = credential_source_home if credential_source_home is not None else Path.home()
    state_directory = source_home / (".codex" if agent == "codex" else ".claude")
    if credential_source_home is not None and (
        source_home.is_symlink() or not source_home.is_dir()
        or state_directory.is_symlink() or not state_directory.is_dir()
    ):
        raise ConfigurationError("preflight credential source must be a real provider directory")
    destination.mkdir(mode=0o700)
    target = _provider_credential_path(agent, destination)
    _prepare_provider_directory(target.parent)
    if token_auth:
        if agent != 'claude' or credential_source_file is not None:
            raise ConfigurationError('invalid token-auth provider home')
        return  # Token stays outside mounted homes; no host history/config/auth copy.
    source = (credential_source_file.expanduser().absolute()
              if credential_source_file is not None
              else _provider_credential_path(agent, source_home))
    _copy_auth_file(source, target)


def _provider_credential_path(agent: str, home: Path) -> Path:
    return home / (".codex/auth.json" if agent == "codex" else ".claude/.credentials.json")


def _claim_sandbox(sandbox: Path, run_id: str, state_root: Path) -> None:
    """Prevent a disposable workspace from being selected by another run root."""
    if sandbox.is_symlink() or (sandbox / "runtime").is_symlink():
        raise ConfigurationError("sandbox workspace and runtime must be real directories")
    if sandbox.exists() and not sandbox.is_dir():
        raise ConfigurationError("sandbox workspace must be a directory")
    marker = sandbox / "runtime" / "owner.json"
    expected = {"run_id": run_id, "state_root": str(state_root)}
    if sandbox.exists() and any(sandbox.iterdir()):
        try:
            recorded = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ConfigurationError("existing sandbox has no valid run owner; choose a fresh workspace") from exc
        if recorded != expected:
            raise ConfigurationError("sandbox workspace belongs to another run")
        return
    sandbox.mkdir(mode=0o700, exist_ok=True)
    (sandbox / "runtime").mkdir(mode=0o700)
    with marker.open("x", encoding="utf-8") as stream:
        json.dump(expected, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())


def _reject_stale_scratch(sandbox: Path) -> None:
    if sandbox.is_symlink() or (sandbox.exists() and (
        not sandbox.is_dir() or any(sandbox.iterdir())
    )):
        raise ConfigurationError(
            "stale scratch exists for a new run; preserve it and choose a fresh workspace"
        )


def _publish_scratch(staging: Path, sandbox: Path) -> None:
    _reject_stale_scratch(sandbox)
    try:
        os.replace(staging, sandbox)
    except OSError as exc:
        raise ConfigurationError("could not publish isolated run scratch") from exc


def _provider_home_manifest_path(run_dir: Path) -> Path:
    return run_dir / "metadata" / "provider-home.json"


def _record_provider_home(run_dir: Path, config: IsolatedRunConfig,
                          home: Path, preflight: dict) -> None:
    record = {
        "run_id": config.run_id,
        "provider": config.agent,
        "model": config.model,
        "provider_home_path": str(home),
        "provider_home_created_fresh": True,
        "provider_home_source": "fresh-with-external-token" if config.claude_oauth_token_file else "fresh-with-private-auth-copy",
        "provider_home_reused_from_other_run": False,
        "reusable_for_other_runs": False,
        "auth_mode": "claude-setup-token" if config.claude_oauth_token_file else "run-private-credential-copy",
        "claude_oauth_token_file": (str(config.claude_oauth_token_file.expanduser().absolute())
                                    if config.claude_oauth_token_file else None),
        "agent_credentials_file": (str(config.agent_credentials_file.expanduser().absolute())
                                   if config.agent_credentials_file is not None else None),
        "sandbox_mode": "same-user-bubblewrap",
        "provider_cli_version": preflight.get("provider_cli_version"),
        "config_sha256": hashlib.sha256(json.dumps(
            config.run_config.serializable(), sort_keys=True, separators=(",", ":"),
        ).encode()).hexdigest(),
        "created_at": utcnow(),
    }
    path = _provider_home_manifest_path(run_dir)
    with path.open("x", encoding="utf-8") as stream:
        json.dump(record, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())


def _verify_provider_home(run_dir: Path, config: IsolatedRunConfig) -> Path:
    home = run_dir / "provider-home"
    manifest = _provider_home_manifest_path(run_dir)
    if manifest.is_symlink() or manifest.parent.is_symlink():
        raise ConfigurationError("provider-home ownership metadata may not be a symlink")
    try:
        record = json.loads(manifest.read_text(encoding="utf-8"))
        info = home.lstat()
    except (OSError, ValueError) as exc:
        raise ConfigurationError("run has no verified persistent provider home; use a fresh run ID") from exc
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077):
        raise ConfigurationError("persistent provider home is not a private real directory")
    if (not isinstance(record, dict) or record.get("run_id") != config.run_id
            or record.get("provider") != config.agent or record.get("model") != config.model
            or record.get("provider_home_path") != str(home)
            or record.get("provider_home_created_fresh") is not True
            or record.get("provider_home_reused_from_other_run") is not False
            or record.get("reusable_for_other_runs") is not False
            or record.get("sandbox_mode") != "same-user-bubblewrap"):
        raise ConfigurationError("persistent provider home ownership does not match this run")
    return home


def _prepare_analysis_environment(destination: Path) -> None:
    python = destination / "bin" / "python"
    if python.is_file():
        return
    if destination.exists() and any(destination.iterdir()):
        raise ConfigurationError("automatic analysis environment directory is non-empty but invalid")
    venv.EnvBuilder(with_pip=True, system_site_packages=True, symlinks=False).create(destination)
    configuration = destination / "pyvenv.cfg"
    lines = []
    for line in configuration.read_text(encoding="utf-8").splitlines():
        key = line.partition("=")[0].strip().lower()
        if key == "home":
            line = "home = /workspace/tool/env/bin"
        elif key == "executable":
            line = "executable = /workspace/tool/env/bin/python"
        elif key == "command":
            line = "command = /workspace/tool/env/bin/python -m venv /workspace/analysis-env"
        lines.append(line)
    configuration.write_text("\n".join(lines) + "\n", encoding="utf-8")
    for script in (destination / "bin").iterdir():
        if not script.is_file() or script.is_symlink():
            continue
        try:
            data = script.read_bytes()
        except OSError:
            continue
        if data.startswith(b"#!") and b"python" in data.partition(b"\n")[0].lower():
            script.write_bytes(b"#!/workspace/analysis-env/bin/python\n" + data.partition(b"\n")[2])


def refresh_snapshot(authoritative: Path, snapshot: Path) -> None:
    snapshot.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    uri = authoritative.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as source, closing(sqlite3.connect(snapshot)) as target:
        source.backup(target)


class _SnapshotRefresh:
    def __init__(self, authoritative: Path, snapshot: Path):
        self.authoritative = authoritative
        self.snapshot = snapshot

    def __call__(self, _run_id: str, _tool: str, _params: dict) -> None:
        refresh_snapshot(self.authoritative, self.snapshot)


class _PathAliases:
    def __init__(self, aliases: dict[str, str]):
        self.aliases = tuple(sorted(aliases.items(), key=lambda item: len(item[0]), reverse=True))

    def __call__(self, value):
        if isinstance(value, dict):
            return {key: self(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self(item) for item in value]
        if isinstance(value, tuple):
            return [self(item) for item in value]
        if isinstance(value, str):
            for source, replacement in self.aliases:
                value = value.replace(source, replacement)
        return value


def _external_path_aliases(db_path: Path) -> dict[str, str]:
    aliases = {}
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        for role, reference, kind in connection.execute(
            "SELECT role,resolved_reference,dependency_kind FROM run_external_dependencies"
        ):
            if kind not in {"EXECUTABLE", "IMMUTABLE_FILE"}:
                continue
            logical = re.sub(r"[^A-Za-z0-9_.-]+", "-", role).strip("-") or "dependency"
            aliases[str(reference)] = f"external-pinned:{logical}"
    return aliases


def _verify_analysis_inputs(run_dir: Path) -> None:
    manifest_path = run_dir / "metadata" / "boundary.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError) as exc:
        raise ConfigurationError("isolated run boundary manifest is unreadable or invalid") from exc
    entries = manifest.get("analysis_inputs", [])
    if not isinstance(entries, list):
        raise ConfigurationError("isolated run analysis-input manifest is invalid")
    stored_root = run_dir / "inputs" / "analysis"
    root = stored_root.resolve()
    for item in entries:
        if not isinstance(item, dict):
            raise ConfigurationError("isolated run analysis-input entry is invalid")
        relative = _validate_manifest_relative_input(item.get("logical_name"))
        stored_path = stored_root / relative
        current = stored_root
        for part in relative.parts:
            current /= part
            if current.is_symlink():
                raise ConfigurationError("archived analysis input contains a symlink")
        path = stored_path.resolve(strict=True)
        if not path.is_relative_to(root) or not path.is_file():
            raise ConfigurationError("archived analysis input escapes its run-owned directory")
        if file_sha256(path) != item.get("sha256"):
            raise ConfigurationError(f"archived analysis input differs from initialization: {relative}")


def _verify_requested_protein_h(run_dir: Path, scientific_inputs: dict[str, Path] | None) -> None:
    requested = (scientific_inputs or {}).get("protein_h.pdb")
    if requested is None:
        return
    try:
        manifest = json.loads(
            (run_dir / "metadata" / "boundary.json").read_text(encoding="utf-8")
        )
    except (OSError, json.JSONDecodeError, TypeError) as exc:
        raise ConfigurationError("isolated run boundary manifest is unreadable or invalid") from exc
    recorded = next(
        (
            item for item in manifest.get("analysis_inputs", [])
            if isinstance(item, dict) and item.get("logical_name") == "protein_h.pdb"
        ),
        None,
    )
    if recorded is None:
        raise ConfigurationError(
            "--protein-h cannot be added when resuming a run initialized without it"
        )
    if file_sha256(requested) != recorded.get("sha256"):
        raise ConfigurationError(
            "--protein-h differs from the immutable input archived at initialization"
        )


def _verify_active_site_policy(run_dir: Path, margin_angstrom: float) -> dict:
    try:
        manifest = json.loads(
            (run_dir / "metadata" / "boundary.json").read_text(encoding="utf-8")
        )
    except (OSError, json.JSONDecodeError, TypeError) as exc:
        raise ConfigurationError("isolated run boundary manifest is unreadable or invalid") from exc
    active_site = manifest.get("active_site")
    if not isinstance(active_site, dict):
        raise ConfigurationError(
            "run predates active-site extraction metadata; initialize a fresh run ID"
        )
    if active_site.get("margin_angstrom") != float(margin_angstrom):
        raise ConfigurationError(
            "active-site margin differs from the immutable initialization policy"
        )
    if active_site.get("status") not in {"CREATED", "SKIPPED"}:
        raise ConfigurationError("active-site extraction metadata is invalid")
    return active_site


def _verify_isolation_manifest(run_dir: Path, expected: dict) -> None:
    try:
        manifest = json.loads((run_dir / "metadata" / "boundary.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError) as exc:
        raise ConfigurationError("isolated run boundary manifest is unreadable or invalid") from exc
    if manifest.get("isolation_mode") != "same-user-bubblewrap":
        raise ConfigurationError("run was not initialized for the same-user Bubblewrap boundary")
    recorded = manifest.get("isolation_metadata")
    if not isinstance(recorded, dict):
        raise ConfigurationError("isolated run has no valid Bubblewrap provenance")
    for key in ("boundary", "bwrap_path", "bwrap_sha256", "mount_policy_version"):
        if recorded.get(key) != expected.get(key):
            raise ConfigurationError(f"Bubblewrap isolation provenance differs for {key}")


def _format_progress_value(value) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, float):
        return f"{value:.3f}"
    return str(value)


def _progress_session_id(session_state: Path | None) -> str | None:
    if session_state is None:
        return None
    try:
        state = json.loads(session_state.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return None
    session_id = state.get("session_id") if isinstance(state, dict) else None
    if not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{7,255}", session_id):
        return None
    return session_id


def _append_progress_line(progress_path: Path, line: str, provider: str,
                          session_state: Path | None) -> None:
    logs = progress_path.parent
    logs.mkdir(mode=0o700, exist_ok=True)
    if logs.is_symlink() or not logs.is_dir():
        raise OSError("progress log directory is not a real directory")
    session_id = _progress_session_id(session_state) or "n/a"
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(progress_path, flags, 0o600)
    with os.fdopen(descriptor, "a", encoding="utf-8") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(f"{line} provider={provider} session={session_id}\n")
        stream.flush()


def _emit_progress(line: str, *, progress_path: Path | None = None,
                   provider: str | None = None, session_state: Path | None = None) -> None:
    print(line, flush=True)
    if progress_path is None or provider is None:
        return
    try:
        _append_progress_line(progress_path, line, provider, session_state)
    except OSError:
        LOGGER.exception("persistent user progress log could not be updated")


def _print_lifecycle(run_id: str, stage: str, *, progress_path: Path | None = None,
                     provider: str | None = None, session_state: Path | None = None) -> None:
    _emit_progress(
        f"[{utcnow()}] CREM-AGENT run={run_id} stage={stage}",
        progress_path=progress_path,
        provider=provider,
        session_state=session_state,
    )


def _report_active_site(run_id: str, active_site: dict, *,
                        progress_path: Path | None = None,
                        provider: str | None = None,
                        session_state: Path | None = None) -> None:
    fields = [
        f"[{utcnow()}] CREM-AGENT",
        f"run={run_id}",
        "stage=active-site-input",
        f"status={_format_progress_value(active_site.get('status'))}",
        f"margin_angstrom={_format_progress_value(active_site.get('margin_angstrom'))}",
    ]
    if active_site.get("status") == "CREATED":
        fields.extend([
            f"atoms={_format_progress_value(active_site.get('selected_atom_count'))}",
            f"residues={_format_progress_value(active_site.get('selected_residue_count'))}",
            "path=/workspace/inputs/analysis/active_site.pdb",
        ])
    else:
        fields.append(f"reason={_format_progress_value(active_site.get('reason'))}")
    _emit_progress(
        " ".join(fields), progress_path=progress_path, provider=provider,
        session_state=session_state,
    )


def _report_diversity_feasibility(run_id: str, top_status: dict, *,
                                  progress_path: Path | None = None,
                                  provider: str | None = None,
                                  session_state: Path | None = None) -> None:
    for warning in top_status.get("feasibility_warnings", []):
        code = warning.get("code")
        fields = [
            f"[{utcnow()}] CREM-AGENT",
            f"run={run_id}",
            "stage=configuration-warning",
            f"code={_format_progress_value(code)}",
            f"max_successful_dockings={_format_progress_value(warning.get('max_successful_dockings'))}",
        ]
        if code == "TOP_N_EXCEEDS_DOCKING_BUDGET":
            fields.extend([
                f"top_n={_format_progress_value(warning.get('top_n'))}",
                "effect=top_set_cannot_become_evaluable",
            ])
        elif code == "MIN_TOP_SCAFFOLDS_EXCEEDS_DOCKING_BUDGET":
            fields.extend([
                f"min_top_scaffolds={_format_progress_value(warning.get('min_top_scaffolds'))}",
                "effect=scaffold_target_cannot_be_reached",
            ])
        else:
            fields.append("effect=unknown")
        fields.append("terminal=false")
        _emit_progress(
            " ".join(fields), progress_path=progress_path, provider=provider,
            session_state=session_state,
        )


def _report_provider_usage(run_id: str, usage: dict, *, progress_path: Path | None = None,
                           provider: str | None = None, session_state: Path | None = None) -> None:
    fields = [
        f"[{utcnow()}] CREM-AGENT",
        f"run={run_id}",
        "stage=provider-usage",
        "usage_scope=run-total",
        f"usage_records={_format_progress_value(usage.get('records'))}",
        f"tokens_input={_format_progress_value(usage.get('input_tokens'))}",
        f"tokens_cache_write={_format_progress_value(usage.get('cache_write_tokens'))}",
        f"tokens_cache_read={_format_progress_value(usage.get('cache_read_tokens'))}",
        f"tokens_output={_format_progress_value(usage.get('output_tokens'))}",
    ]
    if isinstance(usage.get("status"), str):
        fields.insert(4, f"usage_status={usage['status']}")
    if isinstance(usage.get("sessions_count"), int):
        fields.insert(5, f"usage_sessions={usage['sessions_count']}")
    if isinstance(usage.get("turns_count"), int):
        fields.append(f"usage_turns={usage['turns_count']}")
    reasoning = usage.get("reasoning_output_tokens")
    if isinstance(reasoning, int) and reasoning:
        fields.append(f"tokens_reasoning_output={reasoning}")
    if isinstance(usage.get("listed_cost_usd"), (int, float)):
        fields.append(f"listed_cost_usd={usage['listed_cost_usd']:.6f}")
    missing = usage.get("missing_terminal_sessions")
    if isinstance(missing, int) and missing:
        fields.append(f"missing_terminal_sessions={missing}")
    conflicting = usage.get("conflicting_terminal_sessions")
    if isinstance(conflicting, int) and conflicting:
        fields.append(f"conflicting_terminal_sessions={conflicting}")
    missing_turns = usage.get("missing_terminal_turns")
    if isinstance(missing_turns, int) and missing_turns:
        fields.append(f"missing_terminal_turns={missing_turns}")
    conflicting_turns = usage.get("conflicting_terminal_turns")
    if isinstance(conflicting_turns, int) and conflicting_turns:
        fields.append(f"conflicting_terminal_turns={conflicting_turns}")
    _emit_progress(
        " ".join(fields), progress_path=progress_path, provider=provider,
        session_state=session_state,
    )


def _report_service_progress(phase: str, run_id: str, tool: str, params: dict,
                             service: AgentService, error: Exception | None, *,
                             progress_path: Path | None = None,
                             provider: str | None = None,
                             session_state: Path | None = None) -> None:
    task = _PROGRESS_TASKS.get(tool)
    if task is None:
        return
    requested_iteration = params.get("iteration")
    iteration_text = f" iteration={requested_iteration}" if requested_iteration is not None else ""
    if phase == "started":
        _emit_progress(
            f"[{utcnow()}] CREM-AGENT run={run_id} task={task!r}{iteration_text} status=started",
            progress_path=progress_path, provider=provider, session_state=session_state,
        )
        return
    if phase == "failed":
        error_name = type(error).__name__ if error is not None else "unknown"
        _emit_progress(
            f"[{utcnow()}] CREM-AGENT run={run_id} task={task!r}{iteration_text} "
            f"status=failed error={error_name}",
            progress_path=progress_path, provider=provider, session_state=session_state,
        )
        return
    status = service.progress_status()
    fields = [
        f"[{utcnow()}] CREM-AGENT",
        f"run={run_id}",
        f"task={task!r}",
        "status=completed",
        f"iteration={_format_progress_value(status['iteration'])}",
        f"phase={status['iteration_status']}",
        f"generation_requests={status['generation_requests_recorded']}",
        f"products_returned={status['crem_products_returned']}",
        f"products_exploratory={status['exploratory_products_returned']}",
        f"products_path_steps={status['path_step_products_returned']}",
        f"candidate_tokens={status['candidate_tokens_created']}",
        f"candidate_tokens_expired={status['candidate_tokens_expired']}",
        f"candidates_submitted={status['unique_candidates_submitted']}",
        f"candidates_docked={status['successful_candidate_dockings']}",
        f"candidates_failed={status['failed_candidate_dockings']}",
        f"candidates_pending={status['pending_candidate_dockings']}",
        f"best_score={_format_progress_value(status['best_raw_docking_score'])}",
        f"direction={status['score_direction']}",
        f"remaining={status['remaining_budget']}/{status['maximum_budget']}",
        f"seeds={status['seed_molecules']}/{status['required_seeds']}",
        f"docked_seeds={status['successfully_docked_seeds']}/{status['seed_molecules']}",
    ]
    _emit_progress(
        " ".join(fields), progress_path=progress_path, provider=provider,
        session_state=session_state,
    )


def _validate_manifest_relative_input(value) -> Path:
    if not isinstance(value, str) or not value or "\\" in value:
        raise ConfigurationError("isolated run analysis-input name is invalid")
    path = Path(value)
    if path.is_absolute() or any(part in ("", ".", "..") for part in path.parts):
        raise ConfigurationError("isolated run analysis-input name contains traversal")
    return path


class _SeedQueryLogHandler(logging.Handler):
    """Keep seed telemetry in trusted run storage without enabling unrelated logs."""

    def __init__(self, path: Path, provider: str, session_state: Path):
        super().__init__(logging.INFO)
        self.path, self.provider, self.session_state = path, provider, session_state

    def emit(self, record):
        try:
            _append_progress_line(self.path, redact_secret_text(record.getMessage()),
                                  self.provider, self.session_state)
        except OSError:
            self.handleError(record)


def _serve_job(socket_path: Path, runs_root: Path, exports_root: Path, run_id: str,
               snapshot: Path, aliases: dict[str, str], launcher_pid: int,
               progress_path: Path, provider: str, session_state: Path,
               management_token: str, runtime_ncpu: int) -> None:
    os.setsid()
    _set_parent_death_signal(signal.SIGTERM)
    if os.getppid() != launcher_pid:
        raise StateError("isolated-run launcher exited before service containment was established")
    store = RunStore(
        runs_root, exports_root, administrator_input_uids={os.getuid()},
        strict_external_inputs=False,
        manage_permissions=False,
    )
    server = AgentRPCServer(
        socket_path, store, allowed_uids={os.getuid()}, socket_mode=0o600,
        service_factory=lambda path: AgentService(path, runtime_ncpu=runtime_ncpu),
        after_dispatch=_SnapshotRefresh(store.db_path(run_id), snapshot),
        response_transform=_PathAliases(aliases),
        disabled_tools={"export_readonly_snapshot"},
        progress_callback=lambda phase, actual_run_id, tool, params, service, error:
            _report_service_progress(
                phase, actual_run_id, tool, params, service, error,
                progress_path=progress_path, provider=provider,
                session_state=session_state,
            ),
        management_token=management_token, bound_run_id=run_id,
    )
    stopping = False

    def stop_service(_signum, _frame) -> None:
        nonlocal stopping
        if stopping:
            return
        stopping = True
        import threading
        threading.Thread(target=server.shutdown, daemon=True).start()

        def force_stop() -> None:
            time.sleep(10)
            try:
                os.killpg(0, signal.SIGKILL)
            except ProcessLookupError:
                pass

        threading.Thread(target=force_stop, daemon=True).start()

    signal.signal(signal.SIGTERM, stop_service)
    signal.signal(signal.SIGINT, stop_service)
    query_logger = logging.getLogger('crem_agent.seed_queries')
    previous_level, previous_propagate = query_logger.level, query_logger.propagate
    handler = _SeedQueryLogHandler(store.db_path(run_id).parent / 'logs' / 'seed-queries.log',
                                   provider, session_state)
    query_logger.addHandler(handler)
    query_logger.setLevel(logging.INFO)
    query_logger.propagate = False
    try:
        server.serve_forever()
    finally:
        query_logger.removeHandler(handler)
        query_logger.setLevel(previous_level)
        query_logger.propagate = previous_propagate
        handler.close()


def _set_parent_death_signal(signum: int) -> None:
    """Ask Linux to signal the service if its one-command launcher disappears."""
    if sys.platform != "linux":
        raise ConfigurationError("isolated-run process containment requires Linux")
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signum, 0, 0, 0) != 0:  # PR_SET_PDEATHSIG
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def _terminate_process_group(process: multiprocessing.Process, timeout: float = 10) -> None:
    """Gracefully stop the service, then kill its group if active work does not finish."""
    try:
        os.kill(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        if process.is_alive():
            process.terminate()
    process.join(timeout=timeout)
    if process.is_alive():
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            process.kill()
        process.join(timeout=timeout)


def _bwrap_provenance(executable: Path) -> dict:
    try:
        completed = subprocess.run(
            [str(executable), "--version"], capture_output=True, text=True,
            timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        version = "UNAVAILABLE"
    else:
        version = " ".join((completed.stdout or completed.stderr or "").split())[:256] or "UNAVAILABLE"
    return {
        "boundary": "filesystem-namespace",
        "bwrap_path": str(executable),
        "bwrap_sha256": file_sha256(executable),
        "bwrap_version": version,
        "mount_policy_version": ISOLATION_POLICY_VERSION,
    }


def _source_import_root() -> Path:
    package = Path(__file__).resolve().parent
    return package.parent if package.parent.name == "src" else package.parent


def _write_client(tool_bin: Path) -> None:
    tool_bin.mkdir(mode=0o700, parents=True, exist_ok=True)
    destination = tool_bin / "crem-agent"
    content = (
        "#!/workspace/tool/env/bin/python\n"
        "import sys\n"
        "sys.path.insert(0, '/workspace/tool/python')\n"
        "from crem_agent.cli import main\n"
        "raise SystemExit(main())\n"
    ).encode("utf-8")
    if destination.exists():
        if destination.read_bytes() != content:
            raise ConfigurationError("isolated client wrapper unexpectedly differs")
        return
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o700)
    with os.fdopen(fd, "wb") as stream:
        stream.write(content)


def _create_service_socket_directory() -> Path:
    """Create a private short-lived host directory for the Unix socket.

    AF_UNIX pathnames have a small platform limit (108 bytes on Linux), so this
    path must not inherit the length of a user-selected workspace root. The
    directory is mounted at the stable sandbox path ``/workspace/service`` and
    contains no persistent run state.
    """
    try:
        directory = Path(tempfile.mkdtemp(prefix=f"crem-agent-{os.getuid()}-", dir="/tmp"))
    except OSError as exc:
        raise ConfigurationError("could not create private service runtime directory") from exc
    socket_path = directory / "agent.sock"
    if len(os.fsencode(socket_path)) >= 108:
        shutil.rmtree(directory)
        raise ConfigurationError("automatic service socket path exceeds the AF_UNIX limit")
    return directory


def _write_runtime_identity(runtime: Path) -> None:
    runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
    files = {
        "passwd": f"agent:x:{os.getuid()}:{os.getgid()}:isolated agent:/workspace/home:/bin/sh\n",
        "group": f"agent:x:{os.getgid()}:\n",
    }
    for name, content in files.items():
        path = runtime / name
        if path.exists() and path.read_text(encoding="utf-8") != content:
            raise ConfigurationError(f"isolated runtime identity file unexpectedly differs: {name}")
        if not path.exists():
            path.write_text(content, encoding="utf-8")


def build_bwrap_command(config: IsolatedRunConfig, sandbox: Path, socket_path: Path,
                        snapshot: Path, inputs: Path, provider_home: Path,
                        provider_runtime: ProviderRuntime, bwrap: Path,
                        child: list[str] | None = None) -> list[str]:
    tool_prefix = Path(sys.prefix).resolve(strict=True)
    source_root = _source_import_root().resolve(strict=True)
    trusted_tool_path = "/workspace/tool/env/bin:" if config.claude_oauth_token_file else ""
    command = [
        str(bwrap), "--die-with-parent", "--new-session", "--unshare-user",
        "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--hostname", "crem-agent",
        "--cap-drop", "ALL",
        "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/dev/shm",
        "--dir", "/workspace", "--dir", "/workspace/tool", "--dir", "/workspace/tool/provider",
        "--dir", "/workspace/tool/provider-runtime", "--dir", "/workspace/crem-db",
    ]
    provider_mounts = (
        (provider_runtime.mount_source, provider_runtime.mount_target),
        *provider_runtime.additional_mounts,
    )
    provider_directories = set()
    provider_runtime_root = Path("/workspace/tool/provider-runtime")
    for _source, target in provider_mounts:
        parent = Path(target).parent
        if parent != provider_runtime_root and provider_runtime_root not in parent.parents:
            continue
        while parent != provider_runtime_root:
            provider_directories.add(parent.as_posix())
            parent = parent.parent
    for directory in sorted(provider_directories, key=lambda value: (value.count("/"), value)):
        command.extend(("--dir", directory))
    for system_path in ("/usr", "/bin", "/lib", "/lib64"):
        if Path(system_path).exists():
            command.extend(("--ro-bind", system_path, system_path))
    command.extend(("--dir", "/etc"))
    for system_path in (
        "/etc/hosts", "/etc/resolv.conf", "/etc/nsswitch.conf",
        "/etc/localtime", "/etc/ssl", "/etc/pki",
    ):
        if Path(system_path).exists():
            command.extend(("--ro-bind", system_path, system_path))
    command.extend((
        "--ro-bind", str(sandbox / "runtime" / "passwd"), "/etc/passwd",
        "--ro-bind", str(sandbox / "runtime" / "group"), "/etc/group",
    ))
    command.extend((
        "--bind", str(sandbox / "work"), "/workspace/work",
        "--bind", str(provider_home), "/workspace/home",
        "--bind", str(sandbox / "tmp"), "/tmp",
        "--bind", str(sandbox / "analysis-env"), "/workspace/analysis-env",
        "--ro-bind", str(inputs), "/workspace/inputs",
        "--ro-bind", str(snapshot), "/workspace/run.sqlite3",
        "--ro-bind", str(config.run_config.crem_db.resolve(strict=True)), "/workspace/crem-db/v2.db",
        "--ro-bind", str(tool_prefix), "/workspace/tool/env",
        "--ro-bind", str(source_root), "/workspace/tool/python",
        "--ro-bind", str(sandbox / "tool-bin"), "/workspace/tool/bin",
        "--ro-bind", str(socket_path.parent), "/workspace/service",
        "--setenv", "HOME", "/workspace/home",
        "--setenv", "PATH", "/workspace/tool/bin:/workspace/tool/provider:/usr/bin:/bin:"
        + trusted_tool_path + "/workspace/analysis-env/bin",
        "--setenv", "PYTHONPATH", "/workspace/tool/python",
        "--setenv", "PYTHONNOUSERSITE", "1",
        "--setenv", "TMPDIR", "/tmp",
        "--setenv", "XDG_CACHE_HOME", "/workspace/home/.cache",
        "--setenv", "XDG_CONFIG_HOME", "/workspace/home/.config",
        "--setenv", "XDG_DATA_HOME", "/workspace/home/.local/share",
        "--setenv", "XDG_STATE_HOME", "/workspace/home/.local/state",
        "--setenv", "CREM_AGENT_FILESYSTEM_ISOLATED", "1",
    ))
    for source, target in provider_mounts:
        command.extend(("--ro-bind", str(source), target))
    if config.agent == "codex":
        command.extend(("--setenv", "CODEX_HOME", "/workspace/home/.codex"))
    else:
        command.extend(("--setenv", "CLAUDE_CONFIG_DIR", "/workspace/home/.claude"))
    if (inputs / "analysis" / "protein_h.pdb").is_file():
        command.extend((
            "--setenv", "CREM_AGENT_PROTEIN_H_PATH",
            "/workspace/inputs/analysis/protein_h.pdb",
        ))
    if (inputs / "analysis" / "active_site.pdb").is_file():
        command.extend((
            "--setenv", "CREM_AGENT_ACTIVE_SITE_PATH",
            "/workspace/inputs/analysis/active_site.pdb",
        ))
    if provider_runtime.sandbox_executable != f"/workspace/tool/provider/{config.agent}":
        command.extend((
            "--symlink", provider_runtime.sandbox_executable,
            f"/workspace/tool/provider/{config.agent}",
        ))
    for name in ("LANG", "LANGUAGE", "LC_ALL", *_PROXY_ENV_NAMES):
        if value := os.environ.get(name):
            command.extend(("--setenv", name, value))
    if child is None:
        child = [
            "/workspace/tool/bin/crem-agent", "run",
            "--run", config.run_id, "--socket", "/workspace/service/agent.sock",
            "--agent", config.agent, "--model", config.model,
            "--workspace", "/workspace/work", "--analysis-prefix", "/workspace/analysis-env",
            "--max-agent-turns", str(config.max_agent_turns),
            "--max-stalled-turns", str(config.max_stalled_turns),
            "--rollover-context-size", str(config.rollover_context_tokens),
            "--rollover-provider-requests", str(config.rollover_provider_requests),
            "--claude-tools", config.claude_tools,
        ]
        if config.effort:
            child.extend(("--effort", config.effort))
    command.extend(("--chdir", "/workspace/work", "--", *child))
    if config.claude_oauth_token_file is not None:
        source = config.claude_oauth_token_file.expanduser().resolve(strict=True)
        for index, option in enumerate(command[:command.index('--')]):
            if option in {'--bind', '--ro-bind'}:
                exposed = Path(command[index+1]).resolve()
                if source == exposed or source.is_relative_to(exposed):
                    raise ConfigurationError('Claude token source would be visible inside the sandbox; move it outside mounted resources')
    return command


def _wait_for_service(socket_path: Path, run_id: str, process: multiprocessing.Process) -> None:
    deadline = time.monotonic() + 20
    last_error = None
    while time.monotonic() < deadline:
        if not process.is_alive():
            raise StateError(
                "job-local deterministic service exited during startup "
                f"(exit status {process.exitcode})"
            )
        try:
            rpc_call(socket_path, run_id, "inspect_run_state", {})
            return
        except (DatabaseCorruptionError, DatabasePolicyError):
            raise
        except Exception as exc:
            last_error = exc
            time.sleep(0.05)
    detail = ""
    if last_error is not None:
        message = redact_secret_text(str(last_error)).replace("\n", " ").strip()
        if message:
            detail = f"; last readiness error: {message[:512]}"
    raise StateError(f"job-local deterministic service did not become ready{detail}") from last_error


@contextmanager
def _private_bwrap_command(command, private_bwrap_args):
    actual_command = command
    pass_fds: tuple[int, ...] = ()
    arguments_fd = None
    if private_bwrap_args:
        try:
            child_separator = command.index("--")
        except ValueError as exc:
            raise ConfigurationError(
                "private Bubblewrap arguments require an explicit child separator"
            ) from exc
        arguments_fd, write_fd = os.pipe()
        try:
            payload = b"\0".join(item.encode() for item in private_bwrap_args) + b"\0"
            view = memoryview(payload)
            while view:
                written = os.write(write_fd, view)
                if written <= 0:
                    raise OSError("private Bubblewrap argument pipe made no progress")
                view = view[written:]
        except BaseException:
            os.close(arguments_fd)
            raise
        finally:
            os.close(write_fd)
        # Apply private options after the shared builder's --clearenv and public
        # --setenv options, but before the child command. In particular, placing
        # these options at argv[1] would cause the later --clearenv to erase them.
        actual_command = [
            *command[:child_separator], "--args", str(arguments_fd),
            *command[child_separator:],
        ]
        pass_fds = (arguments_fd,)
    try:
        yield actual_command, pass_fds
    finally:
        if arguments_fd is not None:
            os.close(arguments_fd)


def _run_child(command: list[str], *, private_bwrap_args: list[str] | None = None
               ) -> tuple[int, dict | None]:
    with _private_bwrap_command(command, private_bwrap_args) as (actual_command, pass_fds):
        process = subprocess.Popen(
            actual_command, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            pass_fds=pass_fds,
        )
    envelope_lines = None
    try:
        assert process.stdout is not None
        for line in process.stdout:
            if envelope_lines is not None:
                envelope_lines.append(line)
            elif line.strip() == "{":
                envelope_lines = [line]
            else:
                print(line, end="", flush=True)
        status = process.wait()
    except BaseException:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)
        raise
    result = None
    if envelope_lines:
        serialized = "".join(envelope_lines)
        try:
            envelope = json.loads(serialized)
        except (json.JSONDecodeError, TypeError):
            print(serialized, end="", flush=True)
        else:
            if isinstance(envelope, dict) and envelope.get("ok") is True:
                result = envelope.get("result")
            elif isinstance(envelope, dict) and envelope.get("ok") is False:
                if envelope.get("error") == ProviderPermissionError.error_code:
                    raise ProviderPermissionError()
                from .sqlite_state import database_response_error
                database_error = database_response_error(envelope)
                if database_error is not None:
                    raise database_error
                raise StateError(f"isolated agent failed: {envelope.get('error')}: {envelope.get('message')}")
            else:
                print(serialized, end="", flush=True)
    if status == 0 and result is None:
        raise StateError("isolated autonomous child exited successfully without a valid result envelope")
    return status, result


def _run_sandbox_preflight_command(command: list[str], purpose: str, *,
                                   timeout: float = 30, check: bool = True,
                                   oauth_token: str | None = None, session_proxy=None) -> subprocess.CompletedProcess:
    from .claude_auth import TOKEN_ENV, SCRUB_ENV
    private = ['--setenv', TOKEN_ENV, oauth_token, '--setenv', SCRUB_ENV, '1'] if oauth_token else None
    try:
        with _private_bwrap_command(command, private) as (actual, descriptors):
            if session_proxy is None:
                completed = subprocess.run(
                    actual, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    timeout=timeout, check=False, pass_fds=descriptors,
                )
            else:
                with subprocess.Popen(actual, text=True, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, pass_fds=descriptors) as process:
                    try:
                        session_proxy.bind_provider(process.pid)
                        output, _ = process.communicate(timeout=timeout)
                        completed = subprocess.CompletedProcess(actual, process.returncode, output)
                    except BaseException:
                        process.kill()
                        process.communicate()
                        raise
        if oauth_token and completed.stdout:
            completed.stdout = completed.stdout.replace(oauth_token, 'REDACTED')
    except (OSError, subprocess.SubprocessError) as exc:
        raise ConfigurationError(f"isolated {purpose} preflight could not run") from exc
    if check and completed.returncode != 0:
        raise ConfigurationError(f"isolated {purpose} preflight failed")
    return completed


def _validate_claude_cli_capabilities(help_output: str, tool_surface: str, *, token_auth: bool = False) -> None:
    required = {"--disable-slash-commands"}
    if tool_surface != "default":
        required.add("--tools")
    if token_auth:
        required.update({"--allowedTools", "--permission-mode"})
    missing = sorted(option for option in required if option not in help_output)
    if missing:
        raise ConfigurationError(
            f"isolated Claude CLI lacks required options: {', '.join(missing)}"
        )


@contextmanager
def _preflight_tool_service(temporary: Path, run_id: str):
    """Exercise central capability authorization against a disposable write target."""
    from threading import Thread
    from .server import BOUNDARY_TOOLS
    from .schema import migrate, connect
    from .tool_api import ALLOWED_TOOLS

    store = RunStore(temporary / "state")
    run_directory = store.create_run_layout(run_id)
    db_path = run_directory / "run.sqlite"
    migrate(db_path, utcnow())
    capability = secrets.token_urlsafe(32)
    nonce = secrets.token_hex(16)
    with connect(db_path) as connection:
        connection.execute("CREATE TABLE preflight(value TEXT PRIMARY KEY)")
        connection.execute("""INSERT INTO agent_provider_sessions
            (session_id,provider,model,status,started_at,session_token_sha256)
            VALUES(?, 'claude', 'preflight', 'ACTIVE', ?, ?)""",
            (nonce, utcnow(), hashlib.sha256(capability.encode()).hexdigest()))

    class ProbeService:
        metadata = {}
        authorize_agent_session = AgentService.authorize_agent_session

        def __init__(self, path):
            self.db_path = path

        def inspect_run_state(self):
            return {"preflight_nonce": nonce}

        def require_active_run(self):
            pass  # Only this disposable probe is active; no scientific run exists.

        def start_iteration(self, observation=""):
            if observation != nonce:
                raise ConfigurationError("invalid preflight mutation")
            with connect(self.db_path) as connection:
                connection.execute("INSERT OR IGNORE INTO preflight(value) VALUES(?)", (nonce,))
            return {"preflight_nonce": nonce, "authenticated_write": True}

    def mutation_verified():
        with connect(db_path, readonly=True) as connection:
            return [tuple(row) for row in connection.execute("SELECT value FROM preflight")] == [(nonce,)]

    directory = _create_service_socket_directory()
    server = AgentRPCServer(
        directory / "agent.sock", store, bound_run_id=run_id,
        allowed_uids={os.getuid()}, socket_mode=0o600,
        management_token=secrets.token_urlsafe(32),
        disabled_tools=(ALLOWED_TOOLS | BOUNDARY_TOOLS) - {"inspect_run_state", "start_iteration"},
        service_factory=ProbeService,
    )
    failures = []
    def serve():
        try:
            server.serve_forever()
        except Exception as exc:
            failures.append(exc)
    thread = Thread(target=serve, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.socket_path.exists():
            if failures or not thread.is_alive() or time.monotonic() >= deadline:
                raise ConfigurationError("Claude tool preflight service could not start") from (failures[0] if failures else None)
            time.sleep(0.01)
        yield server.socket_path, nonce, capability, mutation_verified
    finally:
        server.shutdown()
        thread.join(timeout=10)
        _remove_private_directory(directory)


def _preflight_claude_tools(config, sandbox, temporary, base, provider_command, oauth_token):
    """Require credential scrubbing and an authenticated disposable typed mutation."""
    from .claude_auth import token_tool_permissions
    from .session_rpc import SessionRPC
    with _preflight_tool_service(temporary, config.run_id) as (socket_path, nonce, capability, mutation_verified):
        proof = sandbox / "work" / f".claude-tool-preflight-{nonce}"
        script = temporary / "inputs" / "claude_tool_preflight.py"
        script.write_text(
            "import json, os, pathlib, subprocess\n"
            "assert 'CLAUDE_CODE_OAUTH_TOKEN' not in os.environ, 'provider credential was not scrubbed'\n"
            "assert 'CREM_AGENT_SESSION_TOKEN' not in os.environ, 'session capability must remain in the runner'\n"
            "result = subprocess.run(" + repr([
                "/workspace/tool/bin/crem-agent", "call", "--run", config.run_id,
                "--socket", "/workspace/service/provider.sock", "start_iteration",
                "--json", json.dumps({"observation": nonce}),
            ]) + ", check=True, text=True, capture_output=True, timeout=30)\n"
            "assert json.loads(result.stdout)['result'] == " + repr({"preflight_nonce": nonce, "authenticated_write": True}) + "\n"
            "pathlib.Path(" + repr(f"/workspace/work/{proof.name}") + ").write_text(" + repr(nonce) + ")\n",
            encoding="utf-8",
        )
        tool_base = (base[0], base[1], socket_path, *base[3:])
        try:
            with SessionRPC(socket_path.parent / 'provider.sock', socket_path, config.run_id, capability).serve() as proxy:
                probe = _run_sandbox_preflight_command(
                    build_bwrap_command(*tool_base, child=[
                        provider_command, "--print", "--output-format", "json",
                        "--safe-mode", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
                        "--disable-slash-commands", "--tools", config.claude_tools,
                        *token_tool_permissions(config.claude_tools), "--model", config.model,
                        "Use Bash to execute exactly: /workspace/tool/env/bin/python "
                        "/workspace/inputs/claude_tool_preflight.py . Do not edit or replace the probe script. "
                        "Report any failure; after successful execution reply OK.",
                    ]),
                    "claude-generation-authentication", timeout=120, check=False,
                    oauth_token=oauth_token, session_proxy=proxy,
                )
            executed = (proof.is_file() and not proof.is_symlink() and proof.read_text() == nonce
                        and mutation_verified())
            return probe, executed
        finally:
            proof.unlink(missing_ok=True)


def preflight_isolated_provider(config: IsolatedRunConfig, sandbox: Path,
                                provider_home: Path, provider_runtime: ProviderRuntime,
                                bwrap: Path) -> dict:
    """Exercise the production mount policy before any authoritative run exists."""
    from .claude_auth import denied_tool_names, read_subscription_token
    oauth_token = read_subscription_token(config.claude_oauth_token_file) if config.claude_oauth_token_file else None
    token_options = {'oauth_token': oauth_token} if oauth_token else {}

    temporary = _reset_private_directory(sandbox / "preflight")
    try:
        inputs = _ensure_directory(temporary / "inputs")
        socket_directory = _ensure_directory(temporary / "service")
        socket_path = socket_directory / "agent.sock"
        socket_path.touch(mode=0o600)
        snapshot = temporary / "run.sqlite3"
        with closing(sqlite3.connect(snapshot)) as connection:
            connection.execute("CREATE TABLE preflight(value INTEGER)")
            connection.commit()

        hidden_paths = [str(config.run_config.crem_db.resolve(strict=True).parent), str(Path.home())]
        assertions = """
import os
import pathlib
import sys
import ctypes

if ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0) != 0:
    raise SystemExit('cannot make the autonomous runner non-dumpable')

probe = pathlib.Path('/workspace/work/.crem-agent-preflight')
probe.write_text('ok', encoding='utf-8')
probe.unlink()
for path in ('/workspace/run.sqlite3', '/workspace/crem-db/v2.db'):
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_APPEND)
    except OSError:
        pass
    else:
        os.close(descriptor)
        raise SystemExit(f'protected file is writable: {path}')
try:
    descriptor = os.open('/workspace/inputs/forbidden', os.O_WRONLY | os.O_CREAT, 0o600)
except OSError:
    pass
else:
    os.close(descriptor)
    raise SystemExit('protected input directory is writable')
for path in sys.argv[1:]:
    if path and pathlib.Path(path).exists():
        raise SystemExit('unintended host path is visible')
"""
        base = (config, sandbox, socket_path, snapshot, inputs, provider_home,
                provider_runtime, bwrap)
        _run_sandbox_preflight_command(
            build_bwrap_command(
                *base,
                child=["/workspace/tool/env/bin/python", "-c", assertions, *hidden_paths],
            ),
            "filesystem-isolation",
        )
        provider_command = f"/workspace/tool/provider/{config.agent}"
        version = _run_sandbox_preflight_command(
            build_bwrap_command(*base, child=[provider_command, "--version"]),
            f"{config.agent}-runtime",
        )
        if config.agent == "claude":
            help_result = _run_sandbox_preflight_command(
                build_bwrap_command(*base, child=[provider_command, "--help"]),
                "claude-capabilities",
            )
            _validate_claude_cli_capabilities(
                help_result.stdout or "", config.claude_tools, token_auth=bool(oauth_token)
            )
            if oauth_token:
                _run_sandbox_preflight_command(
                    build_bwrap_command(*base, child=[
                        "/workspace/tool/env/bin/python", "-c",
                        "import shutil, subprocess\n"
                        "for name, flag in (('bwrap', '--version'), ('socat', '-V')):\n"
                        " path = shutil.which(name, path='/usr/bin:/bin:/workspace/tool/env/bin')\n"
                        " if not path: raise SystemExit('missing sandbox dependency: '+name)\n"
                        " subprocess.run([path, flag], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n",
                    ]),
                    "claude-sandbox-dependencies (install bwrap and socat in the read-only tool environment or /usr/bin)",
                )
        auth = _run_sandbox_preflight_command(
            build_bwrap_command(
                *base, child=subscription_status_command(config.agent, provider_command)
            ),
            f"{config.agent}-authentication",
            check=False, **token_options,
        )
        try:
            validate_subscription_status(config.agent, auth.returncode, auth.stdout or "",
                                         token_auth=bool(oauth_token))
        except ConfigurationError as exc:
            raise _SubscriptionPreflightError(str(exc)) from exc
        if config.agent == "claude":
            # `auth status` can report loggedIn for an expired token. A minimal
            # model request must also exercise tool permissions in setup-token mode.
            tool_executed = True
            if oauth_token:
                probe, tool_executed = _preflight_claude_tools(
                    config, sandbox, temporary, base, provider_command, oauth_token)
            else:
                probe = _run_sandbox_preflight_command(
                    build_bwrap_command(*base, child=[
                        provider_command, "--print", "--output-format", "json",
                        "--safe-mode", "--strict-mcp-config",
                        "--mcp-config", '{"mcpServers":{}}', "--disable-slash-commands",
                        "--tools", "", "--model", config.model, "Reply OK.",
                    ]),
                    "claude-generation-authentication", timeout=120, check=False,
                )
            output = probe.stdout or ""
            authentication_failure = any(marker in output.lower() for marker in (
                "failed to refresh oauth token", "oauth session expired",
                "failed to authenticate", "login expired", "not logged in",
            ))
            try:
                response = json.loads(output)
            except json.JSONDecodeError as exc:
                if authentication_failure:
                    raise _SubscriptionPreflightError(
                        "Claude subscription could not complete an authenticated request"
                    ) from exc
                raise ConfigurationError("isolated Claude authentication probe returned malformed output") from exc
            if oauth_token and denied_tool_names(response) and not authentication_failure:
                raise ProviderPermissionError()
            if (probe.returncode != 0 or not isinstance(response, dict)
                    or response.get("is_error") is not False
                    or not isinstance(response.get("result"), str)):
                if authentication_failure:
                    raise _SubscriptionPreflightError(
                        "Claude subscription could not complete an authenticated request"
                    )
                raise ConfigurationError("isolated Claude authentication probe failed")
            if oauth_token and not tool_executed:
                raise ConfigurationError(
                    "isolated Claude tool preflight did not verify Bash execution, credential scrubbing and an authenticated typed mutation")
        result = {"provider_cli_version": (version.stdout or "").strip()[:200]}
        if oauth_token:
            result['oauth_token_sha256'] = hashlib.sha256(oauth_token.encode()).hexdigest()
        return result
    finally:
        if temporary.is_dir() and not temporary.is_symlink():
            _remove_private_directory(temporary)


def _preflight_resumed_provider(config: IsolatedRunConfig, sandbox: Path,
                                provider_home: Path, provider_runtime: ProviderRuntime,
                                bwrap: Path, *, prefer_source: bool = False) -> dict:
    """Validate a private copy before replacing one run's approved credential."""
    if config.claude_oauth_token_file is not None:
        return preflight_isolated_provider(config, sandbox, provider_home, provider_runtime, bwrap)

    temporary = Path(tempfile.mkdtemp(prefix=".credential-recovery-", dir=sandbox))
    try:
        recovered_from_host = False
        private_home = temporary / "private"
        validated_home = None
        if not prefer_source:
            try:
                prepare_provider_home(config.agent, private_home,
                                      credential_source_home=provider_home)
                result = preflight_isolated_provider(
                    config, sandbox, private_home, provider_runtime, bwrap,
                )
                validated_home = private_home
            except (_SubscriptionPreflightError, _MissingSubscriptionCredential):
                pass
        if validated_home is None:
            host_home = temporary / "host"
            prepare_provider_home(config.agent, host_home,
                                  credential_source_file=config.agent_credentials_file)
            try:
                result = preflight_isolated_provider(
                    config, sandbox, host_home, provider_runtime, bwrap,
                )
            except _SubscriptionPreflightError as exc:
                raise ConfigurationError(
                    "neither the run-private nor the host provider subscription authenticated"
                ) from exc
            validated_home = host_home
            recovered_from_host = True
        _copy_auth_file(
            _provider_credential_path(config.agent, validated_home),
            _provider_credential_path(config.agent, provider_home),
        )
        if recovered_from_host:
            _print_lifecycle(config.run_id, "credential-recovery-from-host")
        return result
    finally:
        _remove_private_directory(temporary)


def run_isolated(config: IsolatedRunConfig) -> dict:
    config.validate()
    # Reject known unsafe state before authentication or provider work on a retry.
    from .sqlite_state import require_run_policy
    early_run_dir = config.state_root.resolve(strict=False) / config.run_id
    if early_run_dir.is_symlink():
        raise ConfigurationError("authoritative run directory may not be a symlink")
    require_run_policy(early_run_dir / 'run.sqlite')
    _print_lifecycle(config.run_id, "preflight")
    bwrap = _regular_executable(config.bwrap_executable, "bwrap")
    preflight_bwrap(bwrap)
    bwrap_provenance = _bwrap_provenance(bwrap)
    provider = _regular_executable(None, config.agent)
    provider_runtime = discover_provider_runtime(config.agent, provider)

    workspace_root = _ensure_directory(config.workspace_root)
    state_root = config.state_root.resolve(strict=False)
    run_dir = state_root / config.run_id
    if run_dir.is_symlink():
        raise ConfigurationError("authoritative run directory may not be a symlink")
    fresh_run = not run_dir.exists()
    if fresh_run:
        resolve_seed_inputs(config.run_config, config.input_seeds)
    credential_source_changed = False
    published_sandbox = workspace_root / f"crem-agent-{config.run_id}"
    if fresh_run:
        _reject_stale_scratch(published_sandbox)
        sandbox = Path(tempfile.mkdtemp(
            prefix=f".init-crem-agent-{config.run_id}-", dir=workspace_root,
        ))
    else:
        sandbox = published_sandbox
        # Ownership is validated before consulting persistent authentication provenance.
        _verify_provider_home(run_dir, config)
        record = json.loads(_provider_home_manifest_path(run_dir).read_text(encoding="utf-8"))
        saved_token_source = record.get('claude_oauth_token_file')
        token_mode = record.get('auth_mode') == 'claude-setup-token'
        if token_mode:
            if config.agent_credentials_file is not None:
                raise ConfigurationError('existing token-auth run cannot switch to credential-file authentication')
            if config.claude_oauth_token_file is None:
                if not isinstance(saved_token_source, str) or not Path(saved_token_source).is_absolute():
                    raise ConfigurationError('invalid persisted Claude token source')
                config = replace(config, claude_oauth_token_file=Path(saved_token_source))
        elif config.claude_oauth_token_file is not None:
            raise ConfigurationError('existing credential-auth run cannot switch authentication mode; use a fresh run ID')
        if config.agent_credentials_file is not None:
            credential_source_changed = (
                str(config.agent_credentials_file.expanduser().absolute())
                != record.get("agent_credentials_file")
            )
        if config.agent_credentials_file is None:
            source = record.get("agent_credentials_file")
            if source is not None:
                if not isinstance(source, str) or not Path(source).is_absolute():
                    raise ConfigurationError("invalid persisted provider credential source")
                config = replace(config, agent_credentials_file=Path(source))
    try:
        if config.claude_oauth_token_file is not None:
            from .claude_auth import read_subscription_token, require_subprocess_scrubbing
            read_subscription_token(config.claude_oauth_token_file)
            require_subprocess_scrubbing(provider.resolve())
        _claim_sandbox(sandbox, config.run_id, state_root)
        for name in (
            "work", "state", "analysis-env", "provider-home", "runtime",
        ):
            _ensure_directory(sandbox / name)
        _reset_private_directory(sandbox / "tmp")
        _reset_private_directory(sandbox / "tool-bin")
        _prepare_analysis_environment(sandbox / "analysis-env")
        _write_client(sandbox / "tool-bin")
        _write_runtime_identity(sandbox / "runtime")
        provider_home = (sandbox / "provider-home" / config.agent if fresh_run
                         else _verify_provider_home(run_dir, config))
        if fresh_run:
            if provider_home.is_symlink():
                raise ConfigurationError("provider home may not be a symlink")
            prepare_provider_home(config.agent, provider_home,
                                  credential_source_file=config.agent_credentials_file,
                                  **({"token_auth": True} if config.claude_oauth_token_file else {}))
        provider_preflight_metadata = {}
        if fresh_run:
            provider_preflight_metadata = preflight_isolated_provider(
                config, sandbox, provider_home, provider_runtime, bwrap,
            )
        else:
            provider_preflight_metadata = _preflight_resumed_provider(
                config, sandbox, provider_home, provider_runtime, bwrap,
                prefer_source=credential_source_changed,
            )
            if config.agent_credentials_file is not None or config.claude_oauth_token_file is not None:
                manifest = _provider_home_manifest_path(run_dir)
                record = json.loads(manifest.read_text(encoding="utf-8"))
                if config.claude_oauth_token_file is not None:
                    record['claude_oauth_token_file'] = str(config.claude_oauth_token_file.expanduser().absolute())
                else:
                    record["agent_credentials_file"] = str(config.agent_credentials_file.expanduser().absolute())
                temporary = None
                try:
                    with tempfile.NamedTemporaryFile(mode="w", dir=manifest.parent,
                                                     delete=False, encoding="utf-8") as stream:
                        temporary = Path(stream.name)
                        json.dump(record, stream, sort_keys=True)
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.replace(temporary, manifest)
                finally:
                    if temporary is not None:
                        temporary.unlink(missing_ok=True)
    except BaseException:
        if fresh_run:
            _remove_private_directory(sandbox)
        raise
    try:
        _print_lifecycle(config.run_id, "preflight-complete")
        state_root = _ensure_directory(config.state_root)
        store = RunStore(
            state_root, state_root / ".exports", administrator_input_uids={os.getuid()},
            strict_external_inputs=False,
            manage_permissions=False,
        )
        run_dir = store.run_dir(config.run_id, require_exists=False)
        if not fresh_run:
            state_action = "resume"
            _print_lifecycle(config.run_id, "resume-run")
            _verify_requested_protein_h(run_dir, config.scientific_inputs)
            active_site = _verify_active_site_policy(
                run_dir, config.active_site_margin_angstrom
            )
            service = AgentService.resume(store.db_path(config.run_id), expected=config.run_config)
            if service.metadata["agent_provider"] != config.agent or service.metadata["agent_model"] != config.model:
                raise ConfigurationError("requested agent/model differs from the existing authoritative run")
        else:
            state_action = "initialize"
            _print_lifecycle(config.run_id, "initialize-run")

            final_home = run_dir / "provider-home"

            def prepare_private_run(staging: Path) -> None:
                staged_home = staging / "provider-home"
                prepare_provider_home(config.agent, staged_home,
                                      credential_source_home=provider_home,
                                      **({"token_auth": True} if config.claude_oauth_token_file else {}))
                _record_provider_home(staging, config, final_home,
                                      provider_preflight_metadata)

            try:
                store.initialize(
                    config.run_id, config.run_config, config.input_seeds,
                    additional_inputs=config.scientific_inputs or {},
                    isolation_mode="same-user-bubblewrap",
                    isolation_metadata=bwrap_provenance,
                    active_site_margin_angstrom=config.active_site_margin_angstrom,
                    prepare_private_run=prepare_private_run,
                )
            except sqlite3.Error as exc:
                LOGGER.error(
                    "SQLite failure during initialize-run run_id=%s run_db=%s crem_db=%s "
                    "sqlite_errorcode=%s sqlite_errorname=%s\n%s",
                    config.run_id, run_dir / "run.sqlite", config.run_config.crem_db,
                    getattr(exc, "sqlite_errorcode", None), getattr(exc, "sqlite_errorname", None),
                    redact_secret_text(traceback.format_exc()),
                )
                raise
            # The published run already owns its provider home. Do not publish
            # the disposable home used for subscription preflight.
            _remove_private_directory(provider_home)
            provider_home = _verify_provider_home(run_dir, config)
            _publish_scratch(sandbox, published_sandbox)
            sandbox = published_sandbox
            active_site = _verify_active_site_policy(
                store.run_dir(config.run_id), config.active_site_margin_angstrom
            )
            service = AgentService(store.db_path(config.run_id))
    except BaseException:
        if fresh_run and sandbox != published_sandbox:
            _remove_private_directory(sandbox)
        raise
    _verify_isolation_manifest(store.run_dir(config.run_id), bwrap_provenance)
    _verify_analysis_inputs(store.run_dir(config.run_id))
    run_dir = store.run_dir(config.run_id)
    progress_path = run_dir / "logs" / "progress.log"
    session_state = sandbox / "work" / "orchestrator.json"
    progress_context = {
        "progress_path": progress_path,
        "provider": config.agent,
        "session_state": session_state,
    }
    _print_lifecycle(config.run_id, f"{state_action}-complete", **progress_context)
    _report_active_site(config.run_id, active_site, **progress_context)
    _report_diversity_feasibility(
        config.run_id, service.top_status(), **progress_context,
    )
    inputs = store.run_dir(config.run_id) / "inputs"
    snapshot = sandbox / "state" / "run.sqlite3"
    refresh_snapshot(store.db_path(config.run_id), snapshot)
    aliases = {
        str(store.db_path(config.run_id)): "/workspace/run.sqlite3",
        str(config.run_config.crem_db.resolve()): "/workspace/crem-db/v2.db",
        str(inputs): "/workspace/inputs",
        str(run_dir): "/workspace",
    }
    aliases.update(_external_path_aliases(store.db_path(config.run_id)))
    socket_directory = _create_service_socket_directory()
    socket_path = socket_directory / "agent.sock"
    management_token = secrets.token_urlsafe(32)
    process = None
    started = False
    try:
        process = multiprocessing.get_context("spawn").Process(
            target=_serve_job,
            args=(socket_path, state_root, state_root / ".exports", config.run_id,
                  snapshot, aliases, os.getpid(), progress_path, config.agent,
                  session_state, management_token, config.run_config.ncpu),
            daemon=False,
        )
        _print_lifecycle(config.run_id, "start-service", **progress_context)
        process.start()
        started = True
        _wait_for_service(socket_path, config.run_id, process)
        _print_lifecycle(config.run_id, "launch-agent", **progress_context)
        command = build_bwrap_command(
            config, sandbox, socket_path, snapshot, inputs, provider_home,
            provider_runtime, bwrap,
        )
        private_args = ["--setenv", "CREM_AGENT_MANAGEMENT_TOKEN", management_token]
        if config.claude_oauth_token_file is not None:
            from .claude_auth import read_subscription_token, TOKEN_ENV
            oauth_token = read_subscription_token(config.claude_oauth_token_file)
            if hashlib.sha256(oauth_token.encode()).hexdigest() != provider_preflight_metadata.get('oauth_token_sha256'):
                raise ConfigurationError('Claude token changed after preflight; retry with a stable token file')
            private_args.extend(['--setenv', TOKEN_ENV, oauth_token])
        exit_code, result = _run_child(command, private_bwrap_args=private_args)
        if exit_code != 0:
            raise StateError(f"isolated autonomous agent exited with status {exit_code}")
        if result is None:
            raise StateError("isolated autonomous child returned no result")
        _print_lifecycle(config.run_id, "agent-complete", **progress_context)
        usage = result.get("provider_usage")
        if isinstance(usage, dict) and usage.get("provider") == config.agent:
            _report_provider_usage(config.run_id, usage, **progress_context)
        return result
    finally:
        if started and process is not None:
            _terminate_process_group(process)
        socket_path.unlink(missing_ok=True)
        if socket_directory.is_dir() and not socket_directory.is_symlink():
            shutil.rmtree(socket_directory)
        _print_lifecycle(config.run_id, "cleanup-complete", **progress_context)
