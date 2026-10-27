"""Controlled live interface probe. Never executes model commands or scientific tools.

Compare shell and typed proposals for identical known tool arguments. This measures
interface adherence and reported usage, not scientific decisions or campaign reliability.
"""
import argparse
from contextlib import redirect_stderr
from dataclasses import replace
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import shlex
import time

from crem_agent.cli import build_parser
from crem_agent.cli_support import CLIError
from crem_agent.errors import AgentToolError, LocalProviderError
from crem_agent.local_provider import LocalHTTPProvider, LocalProviderConfig
from crem_agent.tool_api import validate_tool_params
from crem_agent.util import sanitize_provider_event


TASKS = [
    ("inspect_run_state", {}),
    ("query_seed_fragments", {"limit": 5}),
    ("select_crem_seeds", {"selections": [
        {"fragment_id": 101, "membership_row_id": 201,
         "rationale": "Hypothetical polar-head probe from the supplied bounded query."},
    ]}),
]


def proposed_tool(action):
    if action["action"] == "tool_call":
        tool, params = action["tool"], action["params"]
    elif action["action"] == "command":
        argv = shlex.split(action["command"])
        if not argv or argv[0] != "crem-agent":
            raise ValueError("unexpected command format")
        with redirect_stderr(io.StringIO()):
            parsed = build_parser().parse_args(argv[1:])
        if parsed.command != "call" or parsed.run != "benchmark" or parsed.json is None:
            raise ValueError("unexpected call target or payload format")
        tool, params = parsed.tool, json.loads(parsed.json)
    else:
        raise ValueError("expected a proposed tool action")
    validate_tool_params(tool, params, isolated=True)
    return tool, params


def matches_task(proposal, expected_tool, expected_params):
    tool, params = proposed_tool(proposal)
    if tool != expected_tool:
        return False
    if tool == "select_crem_seeds":
        actual = params["selections"]
        expected = expected_params["selections"]
        return (len(actual) == len(expected) and all(
            (a["fragment_id"], a["membership_row_id"]) == (b["fragment_id"], b["membership_row_id"])
            for a, b in zip(actual, expected)
        ))  # Rationale wording and optional metrics are model-owned.
    if tool == "query_seed_fragments":
        return (params.get("limit") == expected_params["limit"]
                and params.get("offset", 0) == 0 and params.get("min_frequency", 1) == 1)
    return params == expected_params


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="https://llm.ai.e-infra.cz/v1")
    parser.add_argument("--model", required=True)
    parser.add_argument("--api-key-file", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--max-output-tokens", type=int, default=4096)
    parser.add_argument("--timeout", type=float, default=180)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--thinking", choices=["on", "off"])
    group.add_argument("--effort", choices=["low", "medium", "high"])
    args = parser.parse_args()
    config = LocalProviderConfig(
        base_url=args.base_url, model=args.model, allow_remote=True, backend="metacentrum",
        max_context_tokens=131072, max_output_tokens=args.max_output_tokens,
        timeout_seconds=args.timeout, preflight_samples=1,
        thinking=(args.thinking == "on") if args.thinking is not None else None,
        reasoning_effort=args.effort, reasoning_api="openai" if args.effort else None,
    )
    key = args.api_key_file.read_text().strip()
    report = {"timestamp": datetime.now(timezone.utc).isoformat(), "model": args.model,
              "scope": "syntax and usage only; no proposed commands or tools executed",
              "configuration": config.provenance(), "requests": []}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    for mode in ["structured-command", "structured-tool"]:
        provider = LocalHTTPProvider(replace(config, tool_mode=mode), api_key=key)
        schema_bytes = len(json.dumps(provider.action_schema, separators=(",", ":")).encode())
        for tool, params in TASKS:
            instruction = (
                "Syntax-only benchmark using synthetic IDs. Propose this exact tool and JSON parameters: "
                + json.dumps({"tool": tool, "params": params}) + ". "
                + ("Return action=tool_call with tool, params, message and timeout_seconds."
                   if mode == "structured-tool" else
                   "Return action=command. Its command must be one crem-agent call --run benchmark "
                   "TOOL --json SHELL_QUOTED_JSON invocation. Do not use stdin, files, pipelines, or scripts.")
                + " Do not execute anything."
            )
            row = {"mode": mode, "tool": tool, "schema_bytes": schema_bytes}
            start = time.monotonic()
            try:
                result = provider.complete([
                    {"role": "system", "content": provider.system_prompt},
                    {"role": "user", "content": instruction},
                ])
                row["reported_model"] = result["model"]
                row["usage"] = result["usage"]
                row["proposal"] = sanitize_provider_event({
                    key: value for key, value in result["action"].items() if key != "message"
                })
                try:
                    row["valid"] = matches_task(result["action"], tool, params)
                except (AgentToolError, CLIError, ValueError, TypeError, AttributeError, SystemExit):
                    row["valid"] = False
                row["classification"] = "VALID" if row["valid"] else "WRONG_TOOL_ARGUMENTS"
            except LocalProviderError as exc:
                row.update(valid=False, classification=exc.details.get("category"),
                           telemetry=exc.details.get("telemetry"))
            row["seconds"] = round(time.monotonic() - start, 3)
            report["requests"].append(row)
            args.output.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
            print(json.dumps({k: row[k] for k in ["mode", "tool", "classification", "seconds"]}), flush=True)


if __name__ == "__main__":
    main()
