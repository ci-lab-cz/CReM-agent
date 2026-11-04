from __future__ import annotations

import argparse
import json
import os
import sqlite3
import stat
import sys
from pathlib import Path

from .autonomous import AutonomousConfig, local_run_id, run_autonomous
from .cli_support import (CLIError, StructuredArgumentParser, error_envelope,
                          parse_json_object, translate_database_error,
                          translate_filesystem_error)
from .config import RunConfig
from .cli_config import parse_run_args
from .errors import AgentToolError
from .isolated import IsolatedRunConfig, run_isolated
from .rpc import DEFAULT_SOCKET, call as rpc_call
from .service import AgentService, initialize_run
from .tool_api import dispatch_tool


MAX_CALL_PAYLOAD_BYTES = 1024 * 1024


def _bounded_payload_text(text: str) -> str:
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise CLIError("InvalidArguments", "JSON payload must be UTF-8") from exc
    if size > MAX_CALL_PAYLOAD_BYTES:
        raise CLIError(
            "InvalidArguments",
            f"JSON payload exceeds {MAX_CALL_PAYLOAD_BYTES} bytes",
        )
    return text


def _stdin_payload() -> str:
    try:
        return _bounded_payload_text(sys.stdin.read(MAX_CALL_PAYLOAD_BYTES + 1))
    except OSError as exc:
        raise translate_filesystem_error(exc) from exc


def _file_payload(path_text: str) -> str:
    path = Path(path_text)
    flags = os.O_RDONLY
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    descriptor = None
    try:
        descriptor = os.open(path, flags)
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise CLIError("InvalidArguments", "JSON payload path must be a regular file")
        with os.fdopen(descriptor, "rb") as stream:
            descriptor = None  # fdopen now owns the descriptor.
            content = stream.read(MAX_CALL_PAYLOAD_BYTES + 1)
    except OSError as exc:
        raise translate_filesystem_error(exc) from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)
    if len(content) > MAX_CALL_PAYLOAD_BYTES:
        raise CLIError(
            "InvalidArguments",
            f"JSON payload exceeds {MAX_CALL_PAYLOAD_BYTES} bytes",
        )
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CLIError("InvalidArguments", "JSON payload file must be UTF-8") from exc


def _payload(value: str | None, json_file: str | None = None) -> dict:
    if value is not None:
        text = _bounded_payload_text(value)
    elif json_file == "-" or json_file is None:
        text = _stdin_payload()
    else:
        text = _file_payload(json_file)
    return parse_json_object(text)


def _print(value) -> None:
    print(json.dumps(value, indent=2, sort_keys=True, default=str))


def _add_crem_constraints(parser) -> None:
    parser.add_argument("--crem-radius", type=int, choices=range(1, 6),
                        help="fix the CReM radius for this run (default: agent chooses 3..5)")
    parser.add_argument("--crem-parameters", type=parse_json_object, default={}, metavar="JSON",
                        help='run constraints per operation; scalars fix values, lists allow choices, e.g. {"grow":{"min_atoms":[1,2]}}')


def build_parser() -> argparse.ArgumentParser:
    parser = StructuredArgumentParser(description="Deterministic CReM agent tool layer")
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("initialize_run")
    init.add_argument("--config", type=Path, help="YAML run settings; explicit CLI options take precedence")
    init.add_argument("--output", type=Path, required=True)
    init.add_argument("--crem-db", type=Path, required=True)
    init.add_argument("--crem-set", default="chembl33_sa25_noalerts")
    _add_crem_constraints(init)
    init.add_argument("--backend", default="qvina")
    init.add_argument("--docking-score-direction", choices=("minimize", "maximize"))
    init.add_argument("--docking-config", type=Path)
    init.add_argument("--receptor", type=Path)
    init.add_argument("--protonation")
    init.add_argument("--agent-provider", choices=("codex", "claude"), default="codex")
    init.add_argument("--agent-model")
    init.add_argument("--seed", type=int)
    init_seed_policy = init.add_mutually_exclusive_group()
    init_seed_policy.add_argument("--n-seeds", type=int, default=10)
    init_seed_policy.add_argument("--seed-allowance", type=int, help="enable optional reseeding with this lifetime allowance")
    init.add_argument("--initial-seed-target", type=int, default=5, help="recommended initial count in optional mode")
    init.add_argument("--max-successful-dockings", type=int, default=1000)
    init.add_argument("--max-dock-batch", type=int, default=20)
    init.add_argument("--store-shortlist", type=int, default=50)
    init.add_argument("--top-n", type=int, default=100)
    init.add_argument("--min-top-scaffolds", type=int, default=50)
    init.add_argument("--max-ringless-fraction", type=float, default=0.10)
    init.add_argument("--ncpu", type=int)
    init.add_argument("--compatible-query-timeout-seconds", type=float, default=360.0)
    init.add_argument("--compatible-query-memory-mb", type=int, default=8192)
    init.add_argument("--seed-query-timeout-seconds", type=float, default=30.0)
    init.add_argument("--seed-query-memory-mb", type=int, default=8192)
    init.add_argument("--seed-query-max-rows", type=int, default=20000)
    init.add_argument("--seed-query-max-offset", type=int, default=1000)
    init_rollover = init.add_mutually_exclusive_group()
    init_rollover.add_argument(
        "--session-rollover-every", type=int, default=0, metavar="N",
        help="start a fresh provider session every N completed iterations (default: disabled)",
    )
    init_rollover.add_argument(
        "--no-session-rollover", dest="session_rollover_every",
        action="store_const", const=0, help="keep one provider session for the complete run",
    )
    init.add_argument("--seed-poses", type=Path,
                      help="SDF/MOL with scored 3D seed poses; reuse poses/scores without docking")
    init.add_argument("--input-seed-smiles", type=Path,
                      help="seed search SMILES; dock normally unless --seed-poses supplies matching poses/scores")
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
    run.add_argument("--rollover-context-size", dest="rollover_context_tokens",
                     type=int, default=0,
                     help="checkpoint and roll over after a provider invocation reports a "
                          "request at this context size; 0 disables the context trigger")
    run.add_argument("--rollover-provider-requests", type=int, default=0,
                     help="deterministic fallback trigger when provider usage is "
                          "unreported; 0 disables the request cap")
    run.add_argument("--claude-tools", default="Bash,Read,Write",
                     help='comma-separated built-in Claude tools to load ("default" for '
                          "Claude's full set); has no effect for --agent codex")
    isolated = sub.add_parser(
        "isolated-run",
        help="initialize/resume and run an autonomous agent in an automatic Bubblewrap sandbox",
    )
    isolated.add_argument("--run", dest="run_id", required=True)
    isolated.add_argument("--config", type=Path, help="YAML run settings; explicit CLI options take precedence")
    isolated.add_argument(
        "--workspace-root", "--workspace", dest="workspace_root", type=Path, required=True,
        help="user-provided directory under which crem-agent creates disposable isolated state",
    )
    isolated.add_argument(
        "--state-root", type=Path,
        help="persistent service run root (default: <docking-config-directory>/service-runs)",
    )
    isolated.add_argument("--crem-db", type=Path, required=True)
    isolated.add_argument("--crem-set", default="chembl33_sa25_noalerts")
    _add_crem_constraints(isolated)
    isolated.add_argument("--backend", default="qvina")
    isolated.add_argument("--docking-score-direction", choices=("minimize", "maximize"))
    isolated.add_argument("--docking-config", type=Path)
    isolated.add_argument("--receptor", type=Path)
    isolated.add_argument("--protonation")
    isolated.add_argument("--agent", choices=("codex", "claude"), default="codex")
    isolated.add_argument("--agent-credentials-file", type=Path,
                          help="subscription credential file copied privately; source is never mounted")
    isolated.add_argument("--model", required=True)
    isolated.add_argument("--effort", choices=("minimal", "low", "medium", "high", "xhigh", "max"))
    isolated.add_argument("--seed", type=int)
    isolated_seed_policy = isolated.add_mutually_exclusive_group()
    isolated_seed_policy.add_argument("--n-seeds", type=int, default=10)
    isolated_seed_policy.add_argument("--seed-allowance", type=int, help="enable optional reseeding with this lifetime allowance")
    isolated.add_argument("--initial-seed-target", type=int, default=5, help="recommended initial count in optional mode")
    isolated.add_argument("--max-successful-dockings", type=int, default=1000)
    isolated.add_argument("--max-dock-batch", type=int, default=20)
    isolated.add_argument("--store-shortlist", type=int, default=50)
    isolated.add_argument("--top-n", type=int, default=100)
    isolated.add_argument("--min-top-scaffolds", type=int, default=50)
    isolated.add_argument("--max-ringless-fraction", type=float, default=0.10)
    isolated.add_argument("--ncpu", type=int)
    isolated.add_argument("--compatible-query-timeout-seconds", type=float, default=360.0)
    isolated.add_argument("--compatible-query-memory-mb", type=int, default=8192)
    isolated.add_argument("--seed-query-timeout-seconds", type=float, default=30.0)
    isolated.add_argument("--seed-query-memory-mb", type=int, default=8192)
    isolated.add_argument("--seed-query-max-rows", type=int, default=20000)
    isolated.add_argument("--seed-query-max-offset", type=int, default=1000)
    isolated_rollover = isolated.add_mutually_exclusive_group()
    isolated_rollover.add_argument(
        "--session-rollover-every", type=int, default=0, metavar="N",
        help="start a fresh provider session every N completed iterations (default: disabled)",
    )
    isolated_rollover.add_argument(
        "--no-session-rollover", dest="session_rollover_every",
        action="store_const", const=0, help="keep one provider session for the complete run",
    )
    isolated.add_argument("--seed-poses", type=Path,
                          help="SDF/MOL with scored 3D seed poses; reuse poses/scores without docking")
    isolated.add_argument("--input-seed-smiles", type=Path,
                          help="seed search SMILES; dock normally unless --seed-poses supplies matching poses/scores")
    isolated.add_argument(
        "--protein-h", "--protein_h", dest="protein_h", type=Path,
        help=("hydrogenated protein PDB archived for agent analysis/ProLIF only; "
              "does not change the docking receptor"),
    )
    isolated.add_argument(
        "--active-site-margin", type=float, default=5.0, metavar="ANGSTROM",
        help=("margin added to each docking-box face when generating the read-only "
              "active-site PDB (default: 5; use 0 for the strict grid box)"),
    )
    isolated.add_argument(
        "--input", action="append", default=[], metavar="LOGICAL_NAME=PATH",
        help="additional scientific input archived and exposed read-only; may be repeated",
    )
    isolated.add_argument("--bwrap", dest="bwrap_executable", type=Path)
    isolated.add_argument("--max-agent-turns", type=int, default=0)
    isolated.add_argument("--max-stalled-turns", type=int, default=3)
    isolated.add_argument("--rollover-context-size", dest="rollover_context_tokens",
                          type=int, default=0)
    isolated.add_argument("--rollover-provider-requests", type=int, default=0)
    isolated.add_argument("--claude-tools", default="Bash,Read,Write")
    migration = sub.add_parser("migrate-run-schema", help="explicit offline schema upgrade; stop the run first")
    migration.add_argument("--db", type=Path, required=True)
    export = sub.add_parser("export-transformations", help="read-only transformation and lineage export")
    export.add_argument("--db", type=Path, required=True)
    export.add_argument("--run-id", required=True, help="explicit run identifier for stable export keys")
    export.add_argument("--output", type=Path, required=True, help="new JSON or JSON.gz file; never overwritten")
    call = sub.add_parser("call")
    target = call.add_mutually_exclusive_group(required=True)
    target.add_argument("--run", help="production run ID resolved by the isolated service")
    target.add_argument("--db", type=Path, help="direct same-user development database")
    call.add_argument("--socket", type=Path, default=DEFAULT_SOCKET)
    call.add_argument("--local-dev", action="store_true",
                      help="acknowledge that --db bypasses the OS trust boundary")
    call.add_argument("tool")
    payload = call.add_mutually_exclusive_group()
    payload.add_argument("--json", help="JSON object; if omitted, read stdin")
    payload.add_argument(
        "--json-file", metavar="PATH",
        help="read the JSON object from PATH, or from stdin when PATH is -",
    )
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


def _parse_scientific_inputs(values: list[str], protein_h: Path | None = None) -> dict[str, Path]:
    result = {}
    for value in values:
        name, separator, path = value.partition("=")
        if not separator or not name or not path:
            raise CLIError("InvalidArguments", "--input must use LOGICAL_NAME=PATH")
        if name in result:
            raise CLIError("InvalidArguments", f"duplicate --input logical name: {name}")
        result[name] = Path(path)
    if protein_h is not None:
        logical_name = "protein_h.pdb"
        if logical_name in result:
            raise CLIError(
                "InvalidArguments",
                "--protein-h conflicts with --input protein_h.pdb=PATH",
            )
        result[logical_name] = protein_h
    return result


def _run_isolated(config: IsolatedRunConfig):
    try:
        return run_isolated(config)
    except sqlite3.Error as exc:
        raise translate_database_error(exc) from exc
    except OSError as exc:
        raise translate_filesystem_error(exc) from exc


def main(argv: list[str] | None = None) -> int:
    try:
        args = parse_run_args(build_parser(), argv)
        if args.command == "initialize_run":
            kwargs = vars(args).copy()
            kwargs.pop("command")
            kwargs.pop("config")
            output = kwargs.pop("output")
            backend = kwargs.pop("backend")
            radius = kwargs.pop("crem_radius")
            if radius is not None:
                kwargs.update(radius_min=radius, radius_max=radius)
            if kwargs.get("ncpu") is None:
                kwargs.pop("ncpu")
            config = RunConfig(output_db=output, docking_backend=backend, **kwargs)
            result = _initialize(config, config.seed_poses or config.input_seed_smiles)
        elif args.command == "migrate-run-schema":
            from .schema import migrate, schema_version, SCHEMA_VERSION
            from .util import utcnow
            try:
                old_version = schema_version(args.db)
                if old_version not in (22, SCHEMA_VERSION):
                    raise CLIError("InvalidArguments", "only schema 22 or current runs can be migrated")
                migrate(args.db, utcnow())
                result = {"schema_version": SCHEMA_VERSION, "previous_version": old_version}
            except sqlite3.Error as exc:
                raise translate_database_error(exc) from exc
            except OSError as exc:
                raise translate_filesystem_error(exc) from exc
        elif args.command == "export-transformations":
            from .transformation_export import export_transformations
            try:
                result = export_transformations(args.db, args.output, args.run_id)
            except sqlite3.Error as exc:
                raise translate_database_error(exc) from exc
            except OSError as exc:
                raise translate_filesystem_error(exc) from exc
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
                rollover_context_tokens=args.rollover_context_tokens,
                rollover_provider_requests=args.rollover_provider_requests,
                claude_tools=args.claude_tools,
            ))
        elif args.command == "isolated-run":
            state_root = args.state_root
            if state_root is None:
                if args.docking_config is None:
                    raise CLIError(
                        "InvalidArguments",
                        "--state-root is required when --docking-config is omitted",
                    )
                state_root = args.docking_config.expanduser().resolve().parent / "service-runs"
            run_kwargs = {
                name: getattr(args, name)
                for name in (
                    "seed_allowance", "initial_seed_target", "crem_db", "crem_set", "crem_parameters", "docking_score_direction", "docking_config",
                    "receptor", "protonation", "seed", "n_seeds", "max_successful_dockings",
                    "max_dock_batch", "store_shortlist", "top_n",
                    "min_top_scaffolds",
                    "max_ringless_fraction", "compatible_query_timeout_seconds",
                    "compatible_query_memory_mb", "seed_query_timeout_seconds", "seed_query_memory_mb",
                    "seed_query_max_rows", "seed_query_max_offset", "session_rollover_every", "seed_poses", "input_seed_smiles",
                )
            }
            if args.ncpu is not None:
                run_kwargs["ncpu"] = args.ncpu
            if args.crem_radius is not None:
                run_kwargs.update(radius_min=args.crem_radius, radius_max=args.crem_radius)
            run_config = RunConfig(
                output_db=state_root / args.run_id / "run.sqlite",
                docking_backend=args.backend,
                agent_provider=args.agent,
                agent_model=args.model,
                **run_kwargs,
            )
            result = _run_isolated(IsolatedRunConfig(
                run_id=args.run_id,
                workspace_root=args.workspace_root,
                state_root=state_root,
                run_config=run_config,
                input_seeds=args.seed_poses or args.input_seed_smiles,
                scientific_inputs=_parse_scientific_inputs(args.input, args.protein_h),
                active_site_margin_angstrom=args.active_site_margin,
                agent=args.agent,
                model=args.model,
                effort=args.effort,
                bwrap_executable=args.bwrap_executable,
                agent_credentials_file=args.agent_credentials_file,
                max_agent_turns=args.max_agent_turns,
                max_stalled_turns=args.max_stalled_turns,
                rollover_context_tokens=args.rollover_context_tokens,
                rollover_provider_requests=args.rollover_provider_requests,
                claude_tools=args.claude_tools,
            ))
        else:
            payload = _payload(args.json, args.json_file)
            if args.run:
                if args.local_dev:
                    raise CLIError("InvalidArguments", "--local-dev may only be used with --db")
                result = rpc_call(
                    args.socket, args.run, args.tool, payload,
                    session_token=os.environ.get("CREM_AGENT_SESSION_TOKEN"),
                )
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
