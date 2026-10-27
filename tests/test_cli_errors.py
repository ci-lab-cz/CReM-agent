import io
import json
import sqlite3

import pytest

from crem_agent.cli import MAX_CALL_PAYLOAD_BYTES, main as cli_main
from crem_agent.server import main as server_main
from crem_agent.service import AgentService
from crem_agent.errors import QueryTooBroadError


def _envelope(capsys):
    return json.loads(capsys.readouterr().out)


def _local_args(db, tool, payload):
    return ["call", "--db", str(db), "--local-dev", tool, "--json", payload]


def test_cli_argument_and_json_shape_errors_are_structured(tmp_path, capsys):
    assert cli_main(["call"]) == 2
    assert _envelope(capsys)["error"] == "InvalidArguments"

    assert cli_main(_local_args(tmp_path / "unused.db", "summary", "[]")) == 2
    error = _envelope(capsys)
    assert error["error"] == "InvalidArguments"
    assert error["ok"] is False and "Traceback" not in error["message"]

    assert cli_main(_local_args(tmp_path / "unused.db", "summary", "{")) == 2
    assert _envelope(capsys)["error"] == "InvalidArguments"


def test_cli_reads_json_payload_from_regular_file(run_db, tmp_path, monkeypatch, capsys):
    request = tmp_path / "request.json"
    request.write_text(json.dumps({"limit": 7}))
    monkeypatch.setattr("crem_agent.cli.AgentService.resume", lambda _path: AgentService(run_db))
    captured = {}

    def call(_service, tool, payload):
        captured.update({"tool": tool, "payload": payload})
        return {"accepted": True}

    monkeypatch.setattr("crem_agent.cli._call", call)
    status = cli_main([
        "call", "--db", str(run_db), "--local-dev", "summary",
        "--json-file", str(request),
    ])

    assert status == 0
    assert captured == {"tool": "summary", "payload": {"limit": 7}}
    assert _envelope(capsys)["result"] == {"accepted": True}


@pytest.mark.parametrize("explicit", [False, True])
def test_cli_reads_json_payload_from_stdin(
    run_db, monkeypatch, capsys, explicit,
):
    monkeypatch.setattr("crem_agent.cli.sys.stdin", io.StringIO('{"limit": 9}'))
    monkeypatch.setattr("crem_agent.cli.AgentService.resume", lambda _path: AgentService(run_db))
    captured = {}

    def call(_service, _tool, payload):
        captured.update(payload)
        return {}

    monkeypatch.setattr("crem_agent.cli._call", call)
    args = ["call", "--db", str(run_db), "--local-dev", "summary"]
    if explicit:
        args.extend(["--json-file", "-"])

    assert cli_main(args) == 0
    assert captured == {"limit": 9}
    _envelope(capsys)


def test_cli_rejects_multiple_json_sources(tmp_path, capsys):
    status = cli_main([
        "call", "--db", str(tmp_path / "unused.db"), "--local-dev", "summary",
        "--json", "{}", "--json-file", "request.json",
    ])

    assert status == 2
    assert _envelope(capsys)["error"] == "InvalidArguments"


@pytest.mark.parametrize("source", ["file", "stdin", "inline"])
def test_cli_rejects_oversized_json_payload(source, tmp_path, monkeypatch, capsys):
    content = " " * (MAX_CALL_PAYLOAD_BYTES + 1)
    args = ["call", "--db", str(tmp_path / "unused.db"), "--local-dev", "summary"]
    if source == "file":
        request = tmp_path / "request.json"
        request.write_text(content)
        args.extend(["--json-file", str(request)])
    elif source == "stdin":
        monkeypatch.setattr("crem_agent.cli.sys.stdin", io.StringIO(content))
        args.extend(["--json-file", "-"])
    else:
        args.extend(["--json", content])

    assert cli_main(args) == 2
    error = _envelope(capsys)
    assert error["error"] == "InvalidArguments"
    assert error["message"] == f"JSON payload exceeds {MAX_CALL_PAYLOAD_BYTES} bytes"


def test_cli_rejects_non_regular_json_file(tmp_path, capsys):
    assert cli_main([
        "call", "--db", str(tmp_path / "unused.db"), "--local-dev", "summary",
        "--json-file", str(tmp_path),
    ]) == 2

    assert _envelope(capsys) == {
        "ok": False,
        "error": "InvalidArguments",
        "message": "JSON payload path must be a regular file; use --json-file - to read stdin, "
                   "or write a regular JSON file first",
    }


def test_cli_json_file_parse_error_does_not_echo_payload(tmp_path, capsys):
    request = tmp_path / "request.json"
    request.write_text('{"private-marker":')

    assert cli_main([
        "call", "--db", str(tmp_path / "unused.db"), "--local-dev", "summary",
        "--json-file", str(request),
    ]) == 2

    error = _envelope(capsys)
    assert error["error"] == "InvalidArguments"
    assert "private-marker" not in error["message"]


@pytest.mark.parametrize("source", ["file", "stdin"])
def test_cli_rejects_non_utf8_json_without_echoing_content(source, tmp_path, monkeypatch, capsys):
    args = ["call", "--db", str(tmp_path / "unused.db"), "--local-dev", "summary"]
    if source == "file":
        request = tmp_path / "request.json"
        request.write_bytes(b'{"private-marker":"\xff"}')
        args.extend(["--json-file", str(request)])
    else:
        monkeypatch.setattr("crem_agent.cli.sys.stdin", io.StringIO("\udcff"))
        args.extend(["--json-file", "-"])

    assert cli_main(args) == 2
    error = _envelope(capsys)
    assert error["error"] == "InvalidArguments"
    assert error["message"] in {"JSON payload must be UTF-8", "JSON payload file must be UTF-8"}
    assert "private-marker" not in error["message"]


@pytest.mark.parametrize(
    "tool,payload",
    [("get_candidate_properties", {}), ("summary", {"unexpected_parameter": True})],
)
def test_cli_missing_and_extra_tool_fields_are_structured(
    run_db, monkeypatch, capsys, tool, payload,
):
    monkeypatch.setattr("crem_agent.cli.AgentService.resume", lambda _path: AgentService(run_db))

    assert cli_main(_local_args(run_db, tool, json.dumps(payload))) == 2

    error = _envelope(capsys)
    assert error["ok"] is False
    assert error["error"] == "ConfigurationError"
    assert "Traceback" not in error["message"]


def test_cli_candidate_properties_wrong_type_is_invalid_arguments(
    run_db, monkeypatch, capsys,
):
    monkeypatch.setattr("crem_agent.cli.AgentService.resume", lambda _path: AgentService(run_db))

    assert cli_main(_local_args(
        run_db, "get_candidate_properties", json.dumps({"smiles": ["CC", "CCC"]}),
    )) == 2

    error = _envelope(capsys)
    assert error == {
        "ok": False,
        "error": "InvalidArguments",
        "message": "get_candidate_properties.smiles must be a single SMILES string",
    }


def test_cli_locked_database_error_is_structured(tmp_path, monkeypatch, capsys):
    def fail(_path):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr("crem_agent.cli.AgentService.resume", fail)

    assert cli_main(_local_args(tmp_path / "run.db", "summary", "{}")) == 2
    error = _envelope(capsys)
    assert error["error"] == "DatabaseError"
    assert error["message"] == "database is locked"


def test_cli_actual_corrupt_database_error_is_structured(tmp_path, capsys):
    database = tmp_path / "corrupt.db"
    database.write_bytes(b"not a SQLite database")

    assert cli_main(_local_args(database, "summary", "{}")) == 2

    error = _envelope(capsys)
    assert error["error"] == "DatabaseError"
    assert "not a database" in error["message"]


@pytest.mark.parametrize(
    "failure,category",
    [
        (FileNotFoundError("required input is missing"), "FileNotFound"),
        (PermissionError("input is not readable"), "PermissionDenied"),
    ],
)
def test_cli_expected_filesystem_errors_are_structured(
    tmp_path, monkeypatch, capsys, failure, category,
):
    def fail(_config, _seeds):
        raise failure

    monkeypatch.setattr("crem_agent.cli.initialize_run", fail)
    args = [
        "initialize_run", "--output", str(tmp_path / "run.db"),
        "--crem-db", str(tmp_path / "crem.db"),
    ]

    assert cli_main(args) == 2
    error = _envelope(capsys)
    assert error["error"] == category
    assert "Traceback" not in error["message"]


def test_initialize_cli_records_local_vllm_reasoning_effort(
    tmp_path, monkeypatch, capsys,
):
    captured = {}

    def initialize(config, input_seeds):
        captured.update({"config": config, "input_seeds": input_seeds})
        return {"initialized": True}

    monkeypatch.setattr("crem_agent.cli._initialize", initialize)
    status = cli_main([
        "initialize_run", "--output", str(tmp_path / "run.db"),
        "--crem-db", str(tmp_path / "crem.db"),
        "--agent-provider", "local", "--agent-model", "gpt-oss-120b",
        "--local-base-url", "http://127.0.0.1:8000/v1",
        "--local-backend", "vllm", "--effort", "high",
    ])

    assert status == 0
    assert captured["input_seeds"] is None
    assert captured["config"].agent_provider_config["reasoning_effort"] == "high"
    assert _envelope(capsys) == {
        "ok": True, "result": {"initialized": True},
    }


def test_initialize_cli_rejects_effort_for_nonlocal_provider(tmp_path, capsys):
    status = cli_main([
        "initialize_run", "--output", str(tmp_path / "run.db"),
        "--crem-db", str(tmp_path / "crem.db"), "--effort", "high",
    ])

    assert status == 2
    assert _envelope(capsys) == {
        "ok": False,
        "error": "InvalidArguments",
        "message": "initialize_run --effort requires --agent-provider local",
    }


def test_cli_unexpected_programming_bug_still_surfaces(run_db, monkeypatch):
    monkeypatch.setattr("crem_agent.cli.AgentService.resume", lambda _path: AgentService(run_db))

    def programming_bug(_service, _tool, _payload):
        raise TypeError("intentional programming defect")

    monkeypatch.setattr("crem_agent.cli._call", programming_bug)

    with pytest.raises(TypeError, match="intentional programming defect"):
        cli_main(_local_args(run_db, "summary", "{}"))


def test_cli_query_limit_error_is_structured(run_db, monkeypatch, capsys):
    monkeypatch.setattr("crem_agent.cli.AgentService.resume", lambda _path: AgentService(run_db))

    def limited(_service, _tool, _payload):
        raise QueryTooBroadError("query timed out", details={
            "termination_reason": "timeout", "rows_returned": 0, "truncated": True,
        })

    monkeypatch.setattr("crem_agent.cli._call", limited)
    assert cli_main(_local_args(run_db, "query_compatible_fragments", "{}")) == 2
    error = _envelope(capsys)
    assert error["error"] == "QUERY_TOO_BROAD"
    assert error["details"]["termination_reason"] == "timeout"


def test_server_manifest_argument_type_error_is_structured(tmp_path, capsys):
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"crem_db": str(tmp_path / "crem.db"), "unexpected": True}))

    assert server_main([
        "initialize", "--run", "test-run", "--manifest", str(manifest),
        "--runs-root", str(tmp_path / "runs"),
    ]) == 2

    error = _envelope(capsys)
    assert error["error"] == "InvalidArguments"
    assert "unexpected" in error["message"]
