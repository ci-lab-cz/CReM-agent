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
from .local_provider import DEFAULT_PREFLIGHT_SAMPLES, LocalProviderConfig
from .rpc import DEFAULT_SOCKET, call as rpc_call
from .service import AgentService, initialize_run
from .tool_api import dispatch_tool


MAX_CALL_PAYLOAD_BYTES = 1024 * 1024


def _add_local_provider_options(parser: argparse.ArgumentParser, *, include_key: bool) -> None:
    parser.add_argument(
        "--local-tool-mode", choices=("structured-command", "structured-tool"),
        default="structured-command",
        help="local action interface; structured-tool enables experimental typed scientific tool calls",
    )
    parser.add_argument(
        "--local-base-url", help="loopback HTTP or explicitly enabled HTTPS endpoint ending in /v1",
    )
    parser.add_argument(
        "--local-allow-remote", action="store_true",
        help="explicitly allow a remote HTTPS OpenAI-compatible endpoint",
    )
    if include_key:
        parser.add_argument(
            "--local-api-key-file", type=Path,
            help="optional API key file; alternatively set CREM_AGENT_LOCAL_API_KEY",
        )
    parser.add_argument("--local-timeout", type=float, default=10_800.0, metavar="SECONDS",
                        help="provider HTTP request timeout (default: 10800 seconds / 3 hours)")
    parser.add_argument("--local-max-context-tokens", type=int, default=32_768)
    parser.add_argument("--local-max-output-tokens", type=int, default=4_096)
    parser.add_argument("--local-temperature", type=float, default=0.2)
    parser.add_argument("--local-top-p", type=float, default=0.9)
    parser.add_argument("--local-seed", type=int, default=0)
    parser.add_argument(
        "--local-backend", default="openai-compatible",
        help="operator-declared backend provenance, e.g. llama.cpp, vllm, sglang, or other",
    )
    parser.add_argument("--local-model-sha256")
    parser.add_argument("--local-backend-version")
    parser.add_argument(
        "--local-preflight-samples", type=int, default=DEFAULT_PREFLIGHT_SAMPLES, metavar="N",
        help="strict structured-output requests to sample before a local campaign (default: 100)",
    )
    parser.add_argument(
        "--local-reasoning-api", choices=("openai",),
        help="send standard reasoning_effort for any backend; requires --effort",
    )
    parser.add_argument(
        "--local-thinking", choices=("on", "off"),
        help="opt-in MetaCentrum thinking control; cannot be combined with --effort",
    )
    parser.add_argument(
        "--local-preflight-max-output-tokens", type=int,
        help="explicit preflight output allowance (default: 128, or configured output for reasoning)",
    )
    parser.add_argument(
        "--local-preflight-multiturn", action="store_true",
        help="probe a command proposal and simulated result follow-up; does not execute or validate the command",
    )


def _local_provider_kwargs(args) -> dict:
    return {
        "local_tool_mode": args.local_tool_mode,
        "local_base_url": args.local_base_url,
        "local_allow_remote": args.local_allow_remote,
        "local_timeout_seconds": args.local_timeout,
        "local_max_context_tokens": args.local_max_context_tokens,
        "local_max_output_tokens": args.local_max_output_tokens,
        "local_temperature": args.local_temperature,
        "local_top_p": args.local_top_p,
        "local_seed": args.local_seed,
        "local_backend": args.local_backend,
        "local_model_sha256": args.local_model_sha256,
        "local_backend_version": args.local_backend_version,
        "local_preflight_samples": args.local_preflight_samples,
        "local_reasoning_api": args.local_reasoning_api,
        "local_thinking": None if args.local_thinking is None else args.local_thinking == "on",
        "local_preflight_max_output_tokens": args.local_preflight_max_output_tokens,
        "local_preflight_multiturn": args.local_preflight_multiturn,
    }


def _rollover_context_tokens(args) -> int:
    if args.rollover_context_tokens is not None:
        return args.rollover_context_tokens
    return 0


def _session_rollover_every(args, provider: str) -> int:
    if args.session_rollover_every is not None:
        return args.session_rollover_every
    return 0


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
            raise CLIError(
                "InvalidArguments",
                "JSON payload path must be a regular file; use --json-file - to read stdin, "
                "or write a regular JSON file first",
            )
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
    init.add_argument("--agent-provider", choices=("codex", "claude", "local"), default="codex")
    init.add_argument("--agent-model")
    init.add_argument("--effort", choices=("low", "medium", "high"),
                      help="local vLLM reasoning effort recorded in immutable provenance")
    init.add_argument("--seed", type=int)
    init.add_argument("--max-successful-dockings", type=int, default=1000)
    init.add_argument("--max-dock-batch", type=int, default=20)
    init.add_argument("--store-shortlist", type=int, default=50)
    init.add_argument("--top-n", type=int, default=100)
    init.add_argument("--min-top-scaffolds", type=int, default=50)
    init.add_argument("--max-ringless-fraction", type=float, default=0.10)
    init.add_argument("--ncpu", type=int)
    init.add_argument("--compatible-query-timeout-seconds", type=float, default=360.0)
    init.add_argument("--compatible-query-memory-mb", type=int, default=8192)
    init_rollover = init.add_mutually_exclusive_group()
    init_rollover.add_argument(
        "--session-rollover-every", type=int, default=None, metavar="N",
        help="start a fresh session every N completed iterations (default: disabled)",
    )
    init_rollover.add_argument(
        "--no-session-rollover", dest="session_rollover_every",
        action="store_const", const=0, help="keep one provider session for the complete run",
    )
    init.add_argument("--rollover-context-size", dest="rollover_context_tokens", type=int)
    init.add_argument("--input-seeds", type=Path)
    _add_local_provider_options(init, include_key=False)
    run = sub.add_parser("run", help="start or resume the configured autonomous policy provider")
    run_target = run.add_mutually_exclusive_group(required=True)
    run_target.add_argument("--run", dest="run_id",
                            help="production run ID resolved by the isolated service")
    run_target.add_argument("--db", type=Path,
                            help="direct same-user development database")
    run.add_argument("--socket", type=Path, default=DEFAULT_SOCKET)
    run.add_argument("--local-dev", action="store_true",
                     help="acknowledge that --db has only an advisory, same-user trust boundary")
    run.add_argument("--agent", choices=("codex", "claude", "local"), default="codex",
                     help="provider used as the molecular-search policy")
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
    run.add_argument("--no-local-progress-reminders", dest="local_progress_reminders",
                     action="store_false", help="disable experimental local typed-mode progress reminders")
    run.add_argument("--rollover-context-size", dest="rollover_context_tokens",
                     type=int, default=None,
                     help="checkpoint/roll over at this context size (default: disabled)")
    run.add_argument("--rollover-provider-requests", type=int, default=0,
                     help="deterministic fallback trigger when provider usage is "
                          "unreported; 0 disables the request cap (default: 0)")
    run.add_argument("--claude-tools", default="Bash,Read,Write",
                     help='comma-separated built-in Claude tools to load ("default" for '
                          "Claude's full set); has no effect for --agent codex")
    run.add_argument("--max-output-length-recoveries-per-iteration", type=int, default=2)
    _add_local_provider_options(run, include_key=False)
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
    isolated.add_argument("--agent", choices=("codex", "claude", "local"), default="codex")
    isolated.add_argument("--model", required=True)
    isolated.add_argument("--effort", choices=("minimal", "low", "medium", "high", "xhigh", "max"))
    isolated.add_argument("--seed", type=int)
    isolated.add_argument("--n-seeds", type=int, default=10)
    isolated.add_argument("--max-successful-dockings", type=int, default=1000)
    isolated.add_argument("--max-dock-batch", type=int, default=20)
    isolated.add_argument("--store-shortlist", type=int, default=50)
    isolated.add_argument("--top-n", type=int, default=100)
    isolated.add_argument("--min-top-scaffolds", type=int, default=50)
    isolated.add_argument("--max-ringless-fraction", type=float, default=0.10)
    isolated.add_argument("--ncpu", type=int)
    isolated.add_argument("--compatible-query-timeout-seconds", type=float, default=360.0)
    isolated.add_argument("--compatible-query-memory-mb", type=int, default=8192)
    isolated_rollover = isolated.add_mutually_exclusive_group()
    isolated_rollover.add_argument(
        "--session-rollover-every", type=int, default=None, metavar="N",
        help="start a fresh session every N completed iterations (default: disabled)",
    )
    isolated_rollover.add_argument(
        "--no-session-rollover", dest="session_rollover_every",
        action="store_const", const=0, help="keep one provider session for the complete run",
    )
    isolated.add_argument("--input-seeds", type=Path)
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
    isolated.add_argument("--no-local-progress-reminders", dest="local_progress_reminders",
                          action="store_false", help="disable experimental local typed-mode progress reminders")
    isolated.add_argument("--rollover-context-size", dest="rollover_context_tokens",
                          type=int, default=None)
    isolated.add_argument("--rollover-provider-requests", type=int, default=0)
    isolated.add_argument("--claude-tools", default="Bash,Read,Write")
    isolated.add_argument("--max-output-length-recoveries-per-iteration", type=int, default=2)
    _add_local_provider_options(isolated, include_key=True)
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
            input_seeds = kwargs.pop("input_seeds")
            output = kwargs.pop("output")
            backend = kwargs.pop("backend")
            effort = kwargs.pop("effort")
            local_values = {
                key: kwargs.pop(key)
                for key in tuple(kwargs)
                if key.startswith("local_")
            }
            if kwargs["agent_provider"] == "local":
                provider_config = LocalProviderConfig(
                    base_url=local_values.pop("local_base_url") or "",
                    model=kwargs.get("agent_model") or "",
                    reasoning_effort=effort,
                    **{
                        "timeout_seconds": local_values["local_timeout"],
                        "tool_mode": local_values["local_tool_mode"],
                        "max_context_tokens": local_values["local_max_context_tokens"],
                        "max_output_tokens": local_values["local_max_output_tokens"],
                        "temperature": local_values["local_temperature"],
                        "top_p": local_values["local_top_p"],
                        "seed": local_values["local_seed"],
                        "backend": local_values["local_backend"],
                        "model_sha256": local_values["local_model_sha256"],
                        "backend_version": local_values["local_backend_version"],
                        "preflight_samples": local_values["local_preflight_samples"],
                        "allow_remote": local_values["local_allow_remote"],
                        "reasoning_api": local_values["local_reasoning_api"],
                        "thinking": None if local_values["local_thinking"] is None else local_values["local_thinking"] == "on",
                        "preflight_max_output_tokens": local_values["local_preflight_max_output_tokens"],
                        "preflight_multiturn": local_values["local_preflight_multiturn"],
                    },
                )
                kwargs["agent_provider_config"] = provider_config.provenance()
            elif local_values["local_tool_mode"] != "structured-command":
                raise CLIError("InvalidArguments", "initialize_run --local-tool-mode requires --agent-provider local")
            elif local_values["local_thinking"] is not None:
                raise CLIError("InvalidArguments", "initialize_run --local-thinking requires --agent-provider local")
            elif effort is not None:
                raise CLIError("InvalidArguments", "initialize_run --effort requires --agent-provider local")
            kwargs["session_rollover_every"] = _session_rollover_every(
                args, kwargs["agent_provider"],
            )
            if kwargs["rollover_context_tokens"] is None:
                kwargs["rollover_context_tokens"] = 0
            radius = kwargs.pop("crem_radius")
            if radius is not None:
                kwargs.update(radius_min=radius, radius_max=radius)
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
                local_progress_reminders=args.local_progress_reminders,
                rollover_context_tokens=_rollover_context_tokens(args),
                rollover_provider_requests=args.rollover_provider_requests,
                max_output_length_recoveries_per_iteration=args.max_output_length_recoveries_per_iteration,
                claude_tools=args.claude_tools,
                **_local_provider_kwargs(args),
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
                    "crem_db", "crem_set", "crem_parameters", "docking_score_direction", "docking_config",
                    "receptor", "protonation", "seed", "n_seeds", "max_successful_dockings",
                    "max_dock_batch", "store_shortlist", "top_n",
                    "min_top_scaffolds",
                    "max_ringless_fraction", "compatible_query_timeout_seconds",
                    "compatible_query_memory_mb", "session_rollover_every",
                    "rollover_context_tokens",
                )
            }
            run_kwargs["session_rollover_every"] = _session_rollover_every(args, args.agent)
            run_kwargs["rollover_context_tokens"] = _rollover_context_tokens(args)
            if args.ncpu is not None:
                run_kwargs["ncpu"] = args.ncpu
            if args.crem_radius is not None:
                run_kwargs.update(radius_min=args.crem_radius, radius_max=args.crem_radius)
            run_config = RunConfig(
                output_db=state_root / args.run_id / "run.sqlite",
                docking_backend=args.backend,
                agent_provider=args.agent,
                agent_model=args.model,
                agent_provider_config=(LocalProviderConfig(
                    base_url=args.local_base_url or "", model=args.model,
                    reasoning_effort=args.effort,
                    timeout_seconds=args.local_timeout,
                    tool_mode=args.local_tool_mode,
                    max_context_tokens=args.local_max_context_tokens,
                    max_output_tokens=args.local_max_output_tokens,
                    temperature=args.local_temperature, top_p=args.local_top_p,
                    seed=args.local_seed, backend=args.local_backend,
                    model_sha256=args.local_model_sha256,
                    backend_version=args.local_backend_version,
                    preflight_samples=args.local_preflight_samples,
                    allow_remote=args.local_allow_remote,
                    reasoning_api=args.local_reasoning_api,
                    thinking=None if args.local_thinking is None else args.local_thinking == "on",
                    preflight_max_output_tokens=args.local_preflight_max_output_tokens,
                    preflight_multiturn=args.local_preflight_multiturn,
                ).provenance() if args.agent == "local" else {}),
                **run_kwargs,
            )
            result = _run_isolated(IsolatedRunConfig(
                run_id=args.run_id,
                workspace_root=args.workspace_root,
                state_root=state_root,
                run_config=run_config,
                input_seeds=args.input_seeds,
                scientific_inputs=_parse_scientific_inputs(args.input, args.protein_h),
                active_site_margin_angstrom=args.active_site_margin,
                agent=args.agent,
                model=args.model,
                effort=args.effort,
                bwrap_executable=args.bwrap_executable,
                max_agent_turns=args.max_agent_turns,
                max_stalled_turns=args.max_stalled_turns,
                local_progress_reminders=args.local_progress_reminders,
                rollover_context_tokens=_rollover_context_tokens(args),
                rollover_provider_requests=args.rollover_provider_requests,
                max_output_length_recoveries_per_iteration=args.max_output_length_recoveries_per_iteration,
                claude_tools=args.claude_tools,
                local_api_key_file=args.local_api_key_file,
                **_local_provider_kwargs(args),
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
