from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from .autonomous import AutonomousConfig, local_run_id, run_autonomous
from .cli_support import (CLIError, StructuredArgumentParser, error_envelope,
                          parse_json_object, translate_database_error,
                          translate_filesystem_error)
from .config import RunConfig
from .errors import AgentToolError
from .rpc import DEFAULT_SOCKET, call as rpc_call
from .service import AgentService, initialize_run
from .tool_api import dispatch_tool


def _payload(value: str | None) -> dict:
    try:
        text = value if value is not None else sys.stdin.read()
    except OSError as exc:
        raise translate_filesystem_error(exc) from exc
    return parse_json_object(text)


def _print(value) -> None:
    print(json.dumps(value, indent=2, sort_keys=True, default=str))


def build_parser() -> argparse.ArgumentParser:
    parser = StructuredArgumentParser(description="Deterministic CReM agent tool layer")
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("initialize_run")
    init.add_argument("--output", type=Path, required=True)
    init.add_argument("--crem-db", type=Path, required=True)
    init.add_argument("--crem-set", default="chembl33_sa25_noalerts")
    init.add_argument("--backend", default="qvina")
    init.add_argument("--docking-score-direction", choices=("minimize", "maximize"))
    init.add_argument("--docking-config", type=Path)
    init.add_argument("--receptor", type=Path)
    init.add_argument("--protonation")
    init.add_argument("--agent-provider", choices=("codex", "claude"), default="codex")
    init.add_argument("--agent-model")
    init.add_argument("--seed", type=int)
    init.add_argument("--max-successful-dockings", type=int, default=1000)
    init.add_argument("--max-dock-batch", type=int, default=20)
    init.add_argument("--store-shortlist", type=int, default=50)
    init.add_argument("--top-n", type=int, default=100)
    init.add_argument("--min-top-scaffolds", type=int, default=50)
    init.add_argument("--max-ringless-fraction", type=float, default=0.10)
    init.add_argument("--ncpu", type=int)
    init.add_argument("--compatible-query-timeout-seconds", type=float, default=120.0)
    init.add_argument("--compatible-query-memory-mb", type=int, default=8192)
    init.add_argument("--input-seeds", type=Path)
    run = sub.add_parser("run", help="start or resume a subscription-authenticated Codex/Claude policy")
    run_target = run.add_mutually_exclusive_group(required=True)
    run_target.add_argument("--run", dest="run_id",
                            help="production run ID resolved by the isolated service")
    run_target.add_argument("--db", type=Path,
                            help="direct same-user development database")
    run.add_argument("--socket", type=Path, default=DEFAULT_SOCKET)
    run.add_argument("--local-dev", action="store_true",
                     help="acknowledge that --db has only an advisory, same-user trust boundary")
    run.add_argument("--agent", choices=("codex", "claude"), default="codex",
                     help="subscription CLI used as the molecular-search policy")
    run.add_argument("--model", help="exact provider model identifier; preserved across resume")
    run.add_argument("--effort", choices=("minimal", "low", "medium", "high", "xhigh", "max"),
                     help="provider reasoning effort; validated per agent and preserved across resume")
    run.add_argument("--workspace", type=Path,
                     help="writable analysis workspace (default: XDG state directory)")
    run.add_argument("--analysis-prefix", type=Path, default=Path(sys.prefix),
                     help="writable scientific Python environment used by the search agent")
    run.add_argument("--max-agent-turns", type=int, default=0,
                     help="safety cap across resumes; 0 continues until the run is terminal")
    run.add_argument("--max-stalled-turns", type=int, default=3,
                     help="fail resumably after this many no-progress Codex turns")
    call = sub.add_parser("call")
    target = call.add_mutually_exclusive_group(required=True)
    target.add_argument("--run", help="production run ID resolved by the isolated service")
    target.add_argument("--db", type=Path, help="direct same-user development database")
    call.add_argument("--socket", type=Path, default=DEFAULT_SOCKET)
    call.add_argument("--local-dev", action="store_true",
                      help="acknowledge that --db bypasses the OS trust boundary")
    call.add_argument("tool")
    call.add_argument("--json", help="JSON object; if omitted, read stdin")
    return parser


def _call(service: AgentService, tool: str, p: dict):
    return dispatch_tool(service, tool, p)


def _initialize(config: RunConfig, input_seeds: Path | None):
    try:
        return initialize_run(config, input_seeds)
    except sqlite3.Error as exc:
        raise translate_database_error(exc) from exc
    except OSError as exc:
        raise translate_filesystem_error(exc) from exc


def _local_call(db: Path, tool: str, payload: dict):
    try:
        service = AgentService.resume(db)
        return _call(service, tool, payload)
    except sqlite3.Error as exc:
        raise translate_database_error(exc) from exc
    except OSError as exc:
        raise translate_filesystem_error(exc) from exc


def _run_autonomous(config: AutonomousConfig):
    try:
        return run_autonomous(config)
    except sqlite3.Error as exc:
        raise translate_database_error(exc) from exc
    except OSError as exc:
        raise translate_filesystem_error(exc) from exc


def main(argv: list[str] | None = None) -> int:
    try:
        args = build_parser().parse_args(argv)
        if args.command == "initialize_run":
            kwargs = vars(args).copy()
            kwargs.pop("command")
            input_seeds = kwargs.pop("input_seeds")
            output = kwargs.pop("output")
            backend = kwargs.pop("backend")
            if kwargs.get("ncpu") is None:
                kwargs.pop("ncpu")
            config = RunConfig(output_db=output, docking_backend=backend, **kwargs)
            result = _initialize(config, input_seeds)
        elif args.command == "run":
            if args.db is not None and not args.local_dev:
                raise CLIError(
                    "InvalidArguments",
                    "autonomous --db mode is non-isolated; pass --local-dev explicitly",
                )
            if args.db is None and args.local_dev:
                raise CLIError("InvalidArguments", "--local-dev may only be used with --db")
            result = _run_autonomous(AutonomousConfig(
                run_id=args.run_id or local_run_id(args.db), socket_path=args.socket,
                agent=args.agent, model=args.model, effort=args.effort, db_path=args.db, local_dev=args.local_dev,
                workspace=args.workspace, analysis_prefix=args.analysis_prefix,
                max_agent_turns=args.max_agent_turns,
                max_stalled_turns=args.max_stalled_turns,
            ))
        else:
            payload = _payload(args.json)
            if args.run:
                if args.local_dev:
                    raise CLIError("InvalidArguments", "--local-dev may only be used with --db")
                result = rpc_call(args.socket, args.run, args.tool, payload)
            else:
                if not args.local_dev:
                    raise CLIError(
                        "InvalidArguments",
                        "--db is non-isolated development mode; pass --local-dev explicitly",
                    )
                result = _local_call(args.db, args.tool, payload)
        _print({"ok": True, "result": result})
        return 0
    except CLIError as exc:
        _print(error_envelope(exc.category, exc))
        return 2
    except AgentToolError as exc:
        envelope = error_envelope(getattr(exc, "error_code", type(exc).__name__), exc)
        if hasattr(exc, "details"):
            envelope["details"] = exc.details
        _print(envelope)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
