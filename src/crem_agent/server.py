from __future__ import annotations

import argparse
import grp
import hmac
import json
import logging
import os
import pwd
import re
import socket
import socketserver
import sqlite3
import stat
import struct
import threading
import traceback
from pathlib import Path

from .boundary import RunStore, _open_regular_readonly, validate_run_id
from .cli_support import (CLIError, StructuredArgumentParser, error_envelope,
                          safe_message, translate_database_error,
                          translate_filesystem_error)
from .config import PropertyLimits, RunConfig
from .errors import AgentToolError, ConfigurationError, DatabaseCorruptionError, DockingBackendError
from .rpc import DEFAULT_SOCKET, encode_message, recv_message
from .sqlite_state import check_quarantine, corruption_error, quarantine_database
from .service import AgentService
from .tool_api import (ALLOWED_TOOLS, RUNNER_MANAGED_TOOLS, dispatch_tool,
                       tool_mutates, validate_tool_params)
from .util import redact_secret_text, redact_secret_value, source_tree_sha256, utcnow


BOUNDARY_TOOLS = frozenset({"import_artifact", "export_readonly_snapshot"})
BOUNDARY_PARAM_SCHEMAS = {
    "import_artifact": (
        frozenset({"logical_name", "content_base64"}),
        frozenset({"artifact_type", "sha256", "metadata"}),
    ),
    "export_readonly_snapshot": (frozenset(), frozenset()),
}
LOGGER = logging.getLogger(__name__)

_DIAGNOSTIC_URL_USERINFO = re.compile(r"(?i)([a-z][a-z0-9+.-]*://)[^/@\s]+@")


def _sanitize_backend_diagnostic(value: str) -> str:
    """Redact recognizable credentials without hiding scientific diagnostics."""
    value = _DIAGNOSTIC_URL_USERINFO.sub(r"\1REDACTED@", value)
    return redact_secret_text(value)


def _log_sanitized_exception(message: str) -> None:
    LOGGER.error("%s\n%s", _sanitize_backend_diagnostic(message),
                 _sanitize_backend_diagnostic(traceback.format_exc()))


def _append_backend_error(path: Path, error: DockingBackendError) -> None:
    logs = path.parent
    logs.mkdir(mode=0o700, exist_ok=True)
    if logs.is_symlink() or not logs.is_dir():
        raise OSError("backend error log directory is not a real directory")
    cause = error.__cause__ or error
    diagnostic = "".join(traceback.format_exception(type(error), error, error.__traceback__))
    entry = (
        f"[{utcnow()}] "
        f"incident_id={error.details['incident_id']} stage={error.details['stage']} "
        f"backend={error.backend or 'unknown'}\n"
        f"exception_type={type(cause).__name__}\n"
        f"exception={cause}\n"
        "traceback:\n"
        f"{diagnostic.rstrip()}\n\n"
    )
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(path, flags, 0o600)
    with os.fdopen(descriptor, "a", encoding="utf-8") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(_sanitize_backend_diagnostic(entry))
        stream.flush()
        os.fsync(stream.fileno())


class _ThreadingUnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = False
    block_on_close = True


class AgentRPCServer:
    def __init__(self, socket_path: Path | str, store: RunStore, *, allowed_uids: set[int] | None = None,
                 socket_mode: int = 0o660, socket_gid: int | None = None,
                 service_factory=None, after_dispatch=None, response_transform=None,
                 disabled_tools: set[str] | None = None, progress_callback=None,
                 management_token: str | None = None,
                 bound_run_id: str | None = None):
        self.socket_path = Path(socket_path)
        self.store = store
        self.allowed_uids = allowed_uids
        if socket_mode & 0o007:
            raise ConfigurationError("service socket may not grant permissions to other users")
        self.socket_mode = socket_mode
        self.socket_gid = socket_gid
        self.service_factory = service_factory or AgentService.resume
        self.after_dispatch = after_dispatch
        self.response_transform = response_transform
        self.progress_callback = progress_callback
        if management_token is not None and (
            not isinstance(management_token, str) or len(management_token) < 32
        ):
            raise ConfigurationError("service management capability is invalid")
        self.management_token = management_token
        self.bound_run_id = validate_run_id(bound_run_id) if bound_run_id is not None else None
        self.disabled_tools = frozenset(disabled_tools or ())
        repository_root = Path(__file__).resolve().parents[2]
        source_root = repository_root if (repository_root / "src" / "crem_agent").is_dir() else Path(__file__).resolve().parent
        self.source_sha256 = source_tree_sha256(source_root)
        self._locks: dict[str, threading.RLock] = {}
        self._services: dict[str, AgentService] = {}
        self._database_failures: dict[str, DatabaseCorruptionError] = {}
        self._registry_lock = threading.Lock()
        self._dispatch_context = threading.local()
        self._server: _ThreadingUnixServer | None = None
        self._shutdown_requested = False

    def _prepare_socket(self) -> None:
        self.socket_path.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
        parent_info = self.socket_path.parent.lstat()
        if not stat.S_ISDIR(parent_info.st_mode) or self.socket_path.parent.is_symlink() or parent_info.st_uid != os.geteuid():
            raise ConfigurationError("socket parent must be a real service-owned directory")
        if parent_info.st_mode & 0o022:
            raise ConfigurationError("socket parent may not be writable by group/other")
        os.chmod(self.socket_path.parent, 0o700 if self.socket_mode == 0o600 else 0o755)
        if self.socket_path.exists() or self.socket_path.is_symlink():
            info = self.socket_path.lstat()
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
                raise ConfigurationError("refusing to replace a non-socket or foreign-owned socket path")
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                probe.connect(str(self.socket_path))
            except (ConnectionRefusedError, FileNotFoundError):
                pass
            else:
                raise ConfigurationError("another crem-agent server is already listening")
            finally:
                probe.close()
            self.socket_path.unlink()

    def _peer_allowed(self, connection: socket.socket) -> bool:
        if self.allowed_uids is None:
            return True
        if not hasattr(socket, "SO_PEERCRED"):
            raise ConfigurationError("peer credential checks require Linux SO_PEERCRED")
        raw = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        _pid, uid, _gid = struct.unpack("3i", raw)
        return uid in self.allowed_uids

    def _service_and_lock(self, run_id: str) -> tuple[AgentService, threading.RLock]:
        validate_run_id(run_id)
        try:
            db_path = self.store.db_path(run_id)
        except FileNotFoundError as exc:
            raise ConfigurationError(f"unknown run ID: {run_id}") from exc
        with self._registry_lock:
            if run_id in self._database_failures:
                raise self._database_failures[run_id]
            check_quarantine(db_path)
            lock = self._locks.setdefault(run_id, threading.RLock())
            service = self._services.get(run_id)
            if service is None:
                service = self.service_factory(db_path)
                recorded_hash = service.metadata.get("tool_source_sha256")
                if recorded_hash not in (None, "UNKNOWN", self.source_sha256):
                    raise ConfigurationError("installed deterministic service source differs from run initialization")
                self._services[run_id] = service
        return service, lock

    def _dispatch(self, request: dict) -> tuple[object, list[dict[str, str]]]:
        if not isinstance(request, dict):
            raise ConfigurationError("RPC request must be a JSON object")
        if set(request) - {"run_id", "tool", "params", "management_token", "session_token"}:
            raise ConfigurationError("RPC request contains unknown top-level fields")
        run_id = validate_run_id(request.get("run_id"))
        if self.bound_run_id is not None and run_id != self.bound_run_id:
            raise ConfigurationError("run ID is not available on this service socket")
        tool = request.get("tool")
        params = request.get("params", {})
        if not isinstance(tool, str) or tool not in ALLOWED_TOOLS | BOUNDARY_TOOLS:
            raise ConfigurationError(f"unknown or disallowed tool: {tool}")
        if tool in self.disabled_tools:
            raise ConfigurationError(f"tool is unavailable in this execution mode: {tool}")
        supplied_management_token = request.get("management_token")
        supplied_session_token = request.get("session_token")
        if tool in RUNNER_MANAGED_TOOLS and self.management_token is not None:
            if (not isinstance(supplied_management_token, str)
                    or not hmac.compare_digest(supplied_management_token, self.management_token)):
                raise ConfigurationError("runner-managed tool requires runner authentication")
        elif supplied_management_token is not None:
            raise ConfigurationError("management capability is not accepted for this operation")
        if tool in RUNNER_MANAGED_TOOLS and supplied_session_token is not None:
            raise ConfigurationError("agent session capability is not accepted for runner operations")
        if not isinstance(params, dict):
            raise ConfigurationError("params must be a JSON object")
        if tool in BOUNDARY_TOOLS:
            required, optional = BOUNDARY_PARAM_SCHEMAS[tool]
            missing = required - params.keys()
            unknown = params.keys() - required - optional
            if missing:
                raise ConfigurationError(f"missing required parameters for {tool}: {sorted(missing)}")
            if unknown:
                raise ConfigurationError(f"unknown parameters for {tool}: {sorted(unknown)}")
        else:
            validate_tool_params(tool, params, isolated=True)
        service, lock = self._service_and_lock(run_id)
        # A per-run lock deliberately serializes reads as well as writes. This is
        # small and conservative; separate runs remain concurrent.
        warnings = []
        mutates = tool == "import_artifact" or (
            tool not in BOUNDARY_TOOLS and tool_mutates(tool, params)
        )
        with lock:
            if run_id in self._database_failures:
                raise self._database_failures[run_id]
            # Potential does not mutate scientific state, but it spends worker
            # resources and journal capacity on behalf of the active session.
            needs_session = mutates or tool == "get_transformation_potential"
            if (self.management_token is not None and needs_session
                    and tool not in RUNNER_MANAGED_TOOLS):
                service.authorize_agent_session(
                    supplied_session_token,
                    allow_latest_retired=(tool == "stop_run"),
                    allow_checkpointed=(tool in {
                        "record_open_iteration_checkpoint", "stop_run",
                    }),
                )
            self._notify_progress("started", run_id, tool, params, service)
            try:
                if tool == "import_artifact":
                    result = self.store.import_artifact(service, params)
                elif tool == "export_readonly_snapshot":
                    result = self.store.export_snapshot(run_id)
                elif tool == "get_transformation_potential":
                    result = service.get_transformation_potential(
                        **params, run_id=run_id, session_token=supplied_session_token)
                else:
                    result = dispatch_tool(service, tool, params, isolated=True)
            except Exception as exc:
                error = corruption_error(exc)
                if error is not None:
                    self._quarantine(run_id, error)
                    raise error from exc
                if self.after_dispatch is not None and mutates:
                    self._run_after_dispatch(run_id, tool, params)
                if isinstance(exc, DockingBackendError):
                    try:
                        _append_backend_error(
                            self.store.db_path(run_id).parent / "logs" / "backend-errors.log",
                            exc,
                        )
                    except OSError:
                        _log_sanitized_exception(
                            f"backend diagnostic persistence failed incident_id={exc.details['incident_id']}"
                        )
                self._notify_progress("failed", run_id, tool, params, service, exc)
                raise
            if self.after_dispatch is not None and mutates:
                warning = self._run_after_dispatch(run_id, tool, params)
                if warning is not None:
                    warnings.append(warning)
            if self.response_transform is not None:
                result = self.response_transform(result)
            self._notify_progress("completed", run_id, tool, params, service)
            return result, warnings

    def _quarantine(self, run_id, error):
        with self._registry_lock:
            self._database_failures.setdefault(run_id, error)
        quarantine_database(self.store.db_path(run_id), error)

    def _notify_progress(self, phase: str, run_id: str, tool: str, params: dict,
                         service: AgentService, error: Exception | None = None) -> None:
        if self.progress_callback is None:
            return
        try:
            self.progress_callback(phase, run_id, tool, params, service, error)
        except Exception:
            _log_sanitized_exception("progress reporting failed")

    def _run_after_dispatch(self, run_id: str, tool: str, params: dict) -> dict[str, str] | None:
        try:
            self.after_dispatch(run_id, tool, params)
        except Exception as exc:
            error = corruption_error(exc)
            if error is not None:
                self._quarantine(run_id, error)
                raise error from exc
            _log_sanitized_exception("post-dispatch analysis snapshot refresh failed")
            return {
                "code": "ANALYSIS_SNAPSHOT_STALE",
                "message": "authoritative operation completed but the read-only analysis snapshot could not be refreshed",
            }
        return None

    def dispatch(self, request: dict) -> object:
        result, warnings = self._dispatch(request)
        self._dispatch_context.warnings = warnings
        return result

    def request_response(self, request: object) -> dict:
        try:
            self._dispatch_context.warnings = []
            result = self.dispatch(request)
            warnings = self._dispatch_context.warnings
            response = {"ok": True, "result": result}
            if warnings:
                response["warnings"] = warnings
            return response
        except (sqlite3.Error, DatabaseCorruptionError) as exc:
            error = corruption_error(exc)
            if error is None:
                _log_sanitized_exception("unhandled SQLite RPC failure")
                return {"ok": False, "error": "InternalServiceError", "message": "internal deterministic service error"}
            if isinstance(request, dict):
                run_id = request.get('run_id')
                try:
                    path = self.store.db_path(validate_run_id(run_id))
                except (ConfigurationError, FileNotFoundError):
                    pass
                else:
                    self._quarantine(run_id, error)
            logging.getLogger(__name__).error("run database quarantined incident=%s sqlite=%s", error.details['incident_id'], sqlite3.sqlite_version)
            return {"ok": False, "error": error.error_code, "message": str(error), "details": error.details}
        except AgentToolError as exc:
            message = str(exc)
            if self.response_transform is not None:
                message = self.response_transform(message)
            response = {"ok": False, "error": getattr(exc, "error_code", type(exc).__name__),
                        "message": redact_secret_text(message)}
            if hasattr(exc, "details"):
                details = (
                    self.response_transform(exc.details)
                    if self.response_transform is not None else exc.details
                )
                response["details"] = redact_secret_value(details)
            return response
        except Exception:
            _log_sanitized_exception("unhandled RPC failure")
            return {
                "ok": False,
                "error": "InternalServiceError",
                "message": "internal deterministic service error",
            }

    def serve_forever(self) -> None:
        self._prepare_socket()
        owner = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                try:
                    if not owner._peer_allowed(self.request):
                        raise ConfigurationError("Unix peer identity is not authorized")
                    response = owner.request_response(recv_message(self.request))
                except AgentToolError as exc:
                    response = {"ok": False, "error": getattr(exc, "error_code", type(exc).__name__),
                                "message": redact_secret_text(str(exc))}
                    if hasattr(exc, "details"):
                        response["details"] = redact_secret_value(exc.details)
                except Exception:
                    _log_sanitized_exception("unhandled RPC boundary failure")
                    response = {"ok": False, "error": "InternalServiceError",
                                "message": "internal deterministic service error"}
                try:
                    try:
                        encoded = encode_message(response)
                    except AgentToolError as exc:
                        encoded = encode_message({"ok": False, "error": type(exc).__name__,
                                                  "message": redact_secret_text(str(exc))})
                    self.request.sendall(encoded)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self._server = _ThreadingUnixServer(str(self.socket_path), Handler)
        os.chmod(self.socket_path, self.socket_mode)
        if self.socket_gid is not None:
            os.chown(self.socket_path, -1, self.socket_gid)
        try:
            if not self._shutdown_requested:
                self._server.serve_forever(poll_interval=0.2)
        finally:
            self._server.server_close()
            self.socket_path.unlink(missing_ok=True)

    def shutdown(self) -> None:
        self._shutdown_requested = True
        if self._server is not None:
            self._server.shutdown()


def _octal(value: str) -> int:
    mode = int(value, 8)
    if mode & ~0o777:
        raise argparse.ArgumentTypeError("mode must be an octal permission mode")
    return mode


def _manifest_config(path: Path, output: Path) -> tuple[RunConfig, Path | None]:
    fd, _resolved, _info = _open_regular_readonly(path)
    with os.fdopen(fd, "r", encoding="utf-8") as stream:
        value = json.load(stream)
    if not isinstance(value, dict):
        raise ConfigurationError("initialization manifest must be a JSON object")
    seed_value = value.pop("input_seeds", None)
    seeds = Path(seed_value) if seed_value else None
    if "output_db" in value:
        raise ConfigurationError("manifest may not select output_db; the run store owns that path")
    limits = PropertyLimits(**value.pop("limits", {}))
    for name in ("crem_db", "docking_config", "receptor", "input_seed_smiles", "seed_poses"):
        if value.get(name) is not None:
            value[name] = Path(value[name])
    config = RunConfig(output_db=output, limits=limits, **value)
    return config, seeds or config.seed_poses or config.input_seed_smiles


def build_parser() -> argparse.ArgumentParser:
    parser = StructuredArgumentParser(description="Isolated deterministic CReM agent service")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve")
    serve.add_argument("--socket", type=Path, default=DEFAULT_SOCKET)
    serve.add_argument("--runs-root", type=Path, default=Path("/var/lib/crem-agent/runs"))
    serve.add_argument("--exports-root", type=Path, default=Path("/var/lib/crem-agent/exports"))
    serve.add_argument("--allow-uid", type=int, action="append")
    serve.add_argument("--allow-user", action="append",
                       help="Unix account authorized by SO_PEERCRED; may be repeated")
    serve.add_argument("--socket-mode", type=_octal, default=0o660)
    serve.add_argument("--socket-group")
    init = sub.add_parser("initialize", help="trusted service-administrator operation; not exposed over RPC")
    init.add_argument("--run", required=True)
    init.add_argument("--manifest", type=Path, required=True)
    init.add_argument("--runs-root", type=Path, default=Path("/var/lib/crem-agent/runs"))
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        args = build_parser().parse_args(argv)
        if args.command == "initialize":
            try:
                store = RunStore(args.runs_root)
                config, seeds = _manifest_config(
                    args.manifest, store.run_dir(args.run, require_exists=False) / "run.sqlite"
                )
                result = store.initialize(args.run, config, seeds)
            except (json.JSONDecodeError, UnicodeError, TypeError) as exc:
                raise CLIError("InvalidArguments", f"invalid initialization manifest: {safe_message(exc)}") from exc
            except sqlite3.Error as exc:
                raise translate_database_error(exc) from exc
            except OSError as exc:
                raise translate_filesystem_error(exc) from exc
            print(json.dumps({"ok": True, "result": result}, sort_keys=True, default=str))
            return 0
        try:
            gid = grp.getgrnam(args.socket_group).gr_gid if args.socket_group else None
            allowed_uids = set(args.allow_uid or [])
            allowed_uids.update(pwd.getpwnam(name).pw_uid for name in (args.allow_user or []))
            logging.basicConfig(level=logging.INFO, format="%(message)s")
            server = AgentRPCServer(args.socket, RunStore(args.runs_root, args.exports_root, exports_gid=gid),
                                    allowed_uids=allowed_uids or None,
                                    socket_mode=args.socket_mode, socket_gid=gid)
            server.serve_forever()
        except KeyError as exc:
            raise CLIError("InvalidArguments", f"unknown Unix user or group: {safe_message(exc)}") from exc
        except sqlite3.Error as exc:
            raise translate_database_error(exc) from exc
        except OSError as exc:
            raise translate_filesystem_error(exc) from exc
        return 0
    except CLIError as exc:
        print(json.dumps(error_envelope(exc.category, exc), sort_keys=True))
        return 2
    except AgentToolError as exc:
        print(json.dumps(error_envelope(type(exc).__name__, exc), sort_keys=True))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
