import base64
import hashlib
import io
import json
import os
import re
import shutil
import socket
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from crem_agent.boundary import (RunStore, _copy_regular, _open_regular_readonly,
                                 _require_immutable_regular,
                                 _validate_additional_input_name)
from crem_agent.cli import main as cli_main
from crem_agent.config import RunConfig
from crem_agent.errors import (AgentSessionAuthenticationError, ConfigurationError,
                               DockingBackendError, InvalidArgumentsError,
                               QueryTooBroadError, SessionRolloverRequiredError)
from crem_agent.rpc import call, recv_message
from crem_agent.repository import RunRepository
from crem_agent.schema import connect
from crem_agent.server import AgentRPCServer
from crem_agent.service import AgentService
from crem_agent.tool_api import (ALLOWED_TOOLS, TOOL_PARAM_SCHEMAS, TOOL_PARAM_TYPES,
                                 dispatch_tool, validate_tool_params)
from conftest import add_seed


def _store_with_run(tmp_path, run_db):
    store = RunStore(tmp_path / "runs", tmp_path / "exports")
    run_dir = store.create_run_layout("test-run")
    with sqlite3.connect(run_db) as source, sqlite3.connect(run_dir / "run.sqlite") as target:
        source.backup(target)
    os.chmod(run_dir / "run.sqlite", 0o600)
    return store


def test_run_store_rejects_paths_and_symlinked_runs(tmp_path):
    store = RunStore(tmp_path / "runs")
    with pytest.raises(ConfigurationError):
        store.run_dir("../escape", require_exists=False)
    with pytest.raises(ConfigurationError):
        store.run_dir(".init-hidden", require_exists=False)
    outside = tmp_path / "outside"
    outside.mkdir()
    (store.root / "linked").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ConfigurationError, match="real directory"):
        store.run_dir("linked")


def test_bwrap_run_store_does_not_change_existing_root_permissions(tmp_path):
    root = tmp_path / "same-user-runs"
    root.mkdir(mode=0o775)
    before = root.stat().st_mode
    RunStore(
        root, root / ".exports", administrator_input_uids={os.getuid()},
        strict_external_inputs=False, manage_permissions=False,
    )
    assert root.stat().st_mode == before


@pytest.mark.parametrize("name", ("../escape", "/absolute", "a/../../b", "a\\b"))
def test_additional_input_logical_names_cannot_escape_run_inputs(name):
    with pytest.raises(ConfigurationError):
        _validate_additional_input_name(name)


def test_canonical_crem_db_must_be_administrator_owned_and_read_only(tmp_path):
    database = tmp_path / "crem.db"
    database.write_bytes(b"crem")
    database.chmod(0o444)
    assert _require_immutable_regular(database, frozenset({os.getuid()})) == database

    database.chmod(0o644)
    with pytest.raises(ConfigurationError, match="no filesystem write bits"):
        _require_immutable_regular(database, frozenset({os.getuid()}))

    database.chmod(0o444)
    with pytest.raises(ConfigurationError, match="not administrator-owned"):
        _require_immutable_regular(database, frozenset({os.getuid() + 1}))


def test_admin_initialization_copies_inputs_and_fixes_database_path(tmp_path, monkeypatch):
    store = RunStore(tmp_path / "runs", administrator_input_uids={os.getuid()})
    canonical = tmp_path / "canonical-crem.db"
    canonical.write_bytes(b"crem")
    canonical.chmod(0o440)
    receptor = tmp_path / "receptor.pdbqt"
    receptor.write_text("RECEPTOR")
    protein = tmp_path / "protein.pdbqt"
    protein.write_text("PROTEIN")
    protein_h = tmp_path / "protein_h.pdb"
    protein_h.write_text(
        "ATOM      1   CA ALA A   1       0.000   0.000   0.000  1.00 20.00           C\n"
    )
    setup = tmp_path / "grid.txt"
    setup.write_text(
        "center_x = 0\ncenter_y = 0\ncenter_z = 0\n"
        "size_x = 10\nsize_y = 10\nsize_z = 10\n"
    )
    docking = tmp_path / "dock.yml"
    docking.write_text(
        f"protein: {protein}\nprotein_setup: {setup}\nscript_file: qvina\n"
    )
    executable = tmp_path.parent / "admin-installed-qvina"
    executable.write_text("#!/bin/sh\nexit 0\n")
    executable.chmod(0o500)
    monkeypatch.setattr("crem_agent.boundary.shutil.which", lambda name: str(executable) if name == "qvina" else None)
    monkeypatch.setattr(
        "crem_agent.service.CReMDatabase",
        lambda _path, fragment_set, *_args, **_kwargs: SimpleNamespace(
            info={"version": 2}, fragment_set=fragment_set
        ),
    )
    config = RunConfig(
        output_db=tmp_path / "agent-selected.db", crem_db=canonical,
        docking_config=docking, receptor=receptor,
    )

    def prepare_private_run(staging):
        home = staging / "provider-home"
        home.mkdir(mode=0o700)
        (home / "owner").write_text("abc123")

    result = store.initialize(
        "abc123", config, additional_inputs={"protein_h.pdb": protein_h},
        active_site_margin_angstrom=5.0, prepare_private_run=prepare_private_run,
    )
    assert result["run_id"] == "abc123"
    run_dir = store.root / "abc123"
    assert store.db_path("abc123") == run_dir / "run.sqlite"
    assert (run_dir / "provider-home" / "owner").read_text() == "abc123"
    boundary = json.loads((run_dir / "metadata" / "boundary.json").read_text())
    assert boundary["isolation_mode"] == "unix-service"
    assert boundary["isolation_metadata"] == {}
    assert boundary["active_site"]["status"] == "CREATED"
    assert boundary["active_site"]["margin_angstrom"] == 5.0
    assert boundary["active_site"]["selected_residue_count"] == 1
    active_site = run_dir / "inputs" / "analysis" / "active_site.pdb"
    assert active_site.is_file() and "ALA A   1" in active_site.read_text()
    assert any(
        item["logical_name"] == "active_site.pdb" and item["generated"] is True
        for item in boundary["analysis_inputs"]
    )
    assert protein.read_text() == (store.root / "abc123" / "inputs" / "docking-protein.pdbqt").read_text()
    with connect(store.db_path("abc123"), readonly=True) as conn:
        metadata = json.loads(conn.execute("SELECT config_json FROM run_metadata WHERE id=1").fetchone()[0])
        archived = dict(conn.execute("SELECT role,original_path FROM run_input_files"))
        dependency = conn.execute(
            "SELECT resolved_reference FROM run_external_dependencies WHERE role='docking_config:script_file'"
        ).fetchone()[0]
    assert metadata["output_db"] == "run.sqlite"
    assert metadata["receptor"] == "inputs/receptor"
    assert metadata["docking_config"] == "inputs/docking-config.yml"
    assert all(not Path(value).is_absolute() for value in archived.values())
    assert dependency == str(executable.resolve())
    resumed = AgentService.resume(store.db_path("abc123"))
    assert resumed._real_docking_adapter().config_path == run_dir / "inputs" / "docking-config.yml"

    def failed_private_run(_staging):
        raise ConfigurationError("provider home preparation failed")

    with pytest.raises(ConfigurationError, match="provider home preparation failed"):
        store.initialize("abc124", config, prepare_private_run=failed_private_run)
    assert not (store.root / "abc124").exists()


def test_cli_requires_explicit_acknowledgement_for_same_user_database(capsys):
    assert cli_main(["call", "--db", "/tmp/direct.db", "summary", "--json", "{}"]) == 2
    assert "--local-dev" in capsys.readouterr().out


def test_cli_reports_missing_service_as_structured_error(tmp_path, capsys):
    assert cli_main(["call", "--run", "abc123", "--socket", str(tmp_path / "missing.sock"),
                     "summary", "--json", "{}"]) == 2
    output = capsys.readouterr().out
    assert '"ok": false' in output and "Traceback" not in output


def test_cli_forwards_agent_session_capability_from_environment(
        tmp_path, capsys, monkeypatch):
    calls = []
    token = "s" * 43
    monkeypatch.setenv("CREM_AGENT_SESSION_TOKEN", token)
    monkeypatch.setattr(
        "crem_agent.cli.rpc_call",
        lambda socket_path, run_id, tool, params, **kwargs:
            calls.append((socket_path, run_id, tool, params, kwargs)) or {"status": "ok"},
    )

    assert cli_main([
        "call", "--run", "abc123", "--socket", str(tmp_path / "agent.sock"),
        "summary", "--json", "{}",
    ]) == 0

    assert calls == [(
        tmp_path / "agent.sock", "abc123", "summary", {},
        {"session_token": token},
    )]
    assert token not in capsys.readouterr().out


def test_isolated_server_enforces_provider_generation_capabilities(tmp_path, run_db):
    """Retired providers cannot mutate, even if they retain the normal socket."""
    store = _store_with_run(tmp_path, run_db)
    with connect(store.db_path("test-run")) as conn:
        conn.execute(
            "UPDATE run_metadata SET agent_model='test-model',n_seeds=1,session_rollover_every=1"
        )
    add_seed(RunRepository(store.db_path("test-run")))
    manager = "m" * 43
    token_a = "a" * 43
    token_b = "b" * 43
    server = AgentRPCServer(
        tmp_path / "agent.sock", store, service_factory=AgentService,
        management_token=manager,
    )

    def managed(tool, params):
        return server.dispatch({
            "run_id": "test-run", "tool": tool, "params": params,
            "management_token": manager,
        })

    def mutate(tool, params, token):
        return server.dispatch({
            "run_id": "test-run", "tool": tool, "params": params,
            "session_token": token,
        })

    registration_a = {
        "session_id": "session-00000001", "provider": "codex", "model": "test-model",
        "session_token": token_a,
    }
    with pytest.raises(ConfigurationError, match="runner authentication"):
        server.dispatch({
            "run_id": "test-run", "tool": "register_provider_session",
            "params": registration_a, "session_token": token_a,
        })
    managed("register_provider_session", registration_a)
    analysis = {
        "analysis_type": "TEST", "parameters": {}, "result": {}, "provenance": {},
    }
    with pytest.raises(AgentSessionAuthenticationError):
        server.dispatch({"run_id": "test-run", "tool": "record_custom_analysis", "params": analysis})
    assert mutate("record_custom_analysis", analysis, token_a)["analysis_type"] == "TEST"

    iteration = mutate("start_iteration", {}, token_a)["iteration_id"]
    mutate("finish_iteration", {
        "iteration": iteration, "observation": "test", "conclusion": "complete",
        "ranking_method": {},
        "state": {"current_strategy": {}, "next_step_priorities": []},
    }, token_a)
    with pytest.raises(SessionRolloverRequiredError):
        mutate("record_custom_analysis", analysis, token_a)

    managed("register_provider_session", {
        "session_id": "session-00000002", "provider": "codex", "model": "test-model",
        "session_token": token_b,
    })
    assert mutate("record_custom_analysis", analysis, token_b)["analysis_type"] == "TEST"
    with pytest.raises(AgentSessionAuthenticationError):
        mutate("record_custom_analysis", analysis, token_a)


def test_server_allowlist_custom_analysis_artifact_and_snapshot(tmp_path, run_db):
    store = _store_with_run(tmp_path, run_db)
    server = AgentRPCServer(tmp_path / "agent.sock", store, service_factory=AgentService)

    for forbidden in ("execute_sql", "eval", "exec", "shell", "arbitrary_method", "call_method"):
        with pytest.raises(ConfigurationError, match="disallowed"):
            server.dispatch({"run_id": "test-run", "tool": forbidden, "params": {}})
    with pytest.raises(ConfigurationError, match="filesystem path"):
        server.dispatch({"run_id": "test-run", "tool": "analyze_interactions",
                         "params": {"mol_id": "x", "receptor": "/etc/passwd"}})
    with pytest.raises(ConfigurationError, match="fake/test"):
        server.dispatch({"run_id": "test-run", "tool": "dock_pending",
                         "params": {"iteration": 1, "fake": True}})
    with pytest.raises(ConfigurationError, match="simple"):
        server.dispatch({"run_id": "test-run", "tool": "import_artifact", "params": {
            "logical_name": "../escape", "artifact_type": "CUSTOM_ANALYSIS",
            "content_base64": base64.b64encode(b"x").decode(),
        }})

    uploaded = server.dispatch({
        "run_id": "test-run", "tool": "import_artifact", "params": {
            "logical_name": "contacts.json", "artifact_type": "CUSTOM_ANALYSIS",
            "content_base64": base64.b64encode(b'{"contact": true}').decode(),
            "metadata": {"purpose": "test"},
        },
    })
    analysis = server.dispatch({
        "run_id": "test-run", "tool": "record_custom_analysis", "params": {
            "analysis_type": "CUSTOM_CONTACT_ANALYSIS", "parameters": {"cutoff": 4.0},
            "result": {"contacts": 1}, "provenance": {"script_sha256": "a" * 64, "packages": []},
            "artifact_ids": [uploaded["artifact_id"]],
        },
    })
    assert analysis["evidence_class"] == "AGENT_GENERATED"
    with pytest.raises(ConfigurationError, match="invalid JSON"):
        server.dispatch({
            "run_id": "test-run", "tool": "record_custom_analysis", "params": {
                "analysis_type": "CUSTOM_BAD", "parameters": {}, "result": {"value": float("nan")},
                "provenance": {"packages": []},
            },
        })
    with connect(store.db_path("test-run"), readonly=True) as conn:
        row = conn.execute("SELECT evidence_class,artifact_ids_json FROM agent_analyses").fetchone()
    assert row[0] == "AGENT_GENERATED" and uploaded["artifact_id"] in row[1]

    snapshot = server.dispatch({"run_id": "test-run", "tool": "export_readonly_snapshot", "params": {}})
    copied = tmp_path / "agent-copy.sqlite"
    shutil.copy2(snapshot["path"], copied)
    os.chmod(copied, 0o600)
    with connect(copied) as conn:
        conn.execute("UPDATE run_metadata SET final_stop_reason='TAMPERED' WHERE id=1")
    with connect(store.db_path("test-run"), readonly=True) as conn:
        assert conn.execute("SELECT final_stop_reason FROM run_metadata WHERE id=1").fetchone()[0] is None


def test_isolated_interactions_prefer_hash_validated_archived_protein_h(tmp_path, run_db):
    store = _store_with_run(tmp_path, run_db)
    run_dir = store.run_dir("test-run")
    protein_h = run_dir / "inputs" / "analysis" / "protein_h.pdb"
    protein_h.parent.mkdir(parents=True)
    protein_h.write_text("ATOM hydrogenated\n")
    digest = hashlib.sha256(protein_h.read_bytes()).hexdigest()
    metadata = run_dir / "metadata"
    (metadata / "boundary.json").write_text(json.dumps({
        "analysis_inputs": [{"logical_name": "protein_h.pdb", "sha256": digest}],
    }))
    captured = {}
    service = SimpleNamespace(
        db_path=store.db_path("test-run"),
        metadata={"config_json": "{}"},
        analyze_interactions=lambda **kwargs: captured.update(kwargs) or {"ok": True},
    )

    assert dispatch_tool(
        service, "analyze_interactions", {"mol_id": "mol-1"}, isolated=True
    ) == {"ok": True}
    assert captured["receptor"] == protein_h
    assert captured["receptor_logical_name"] == "protein_h.pdb"

    protein_h.write_text("ATOM changed\n")
    with pytest.raises(ConfigurationError, match="differs from initialization"):
        dispatch_tool(
            service, "analyze_interactions", {"mol_id": "mol-1"}, isolated=True
        )
    protein_h.unlink()
    with pytest.raises(ConfigurationError, match="differs from initialization"):
        dispatch_tool(
            service, "analyze_interactions", {"mol_id": "mol-1"}, isolated=True
        )


def test_isolated_interactions_fall_back_to_archived_receptor(tmp_path, run_db):
    store = _store_with_run(tmp_path, run_db)
    run_dir = store.run_dir("test-run")
    receptor = run_dir / "inputs" / "receptor"
    receptor.write_text("RECEPTOR\n")
    digest = hashlib.sha256(receptor.read_bytes()).hexdigest()
    with connect(store.db_path("test-run")) as conn:
        conn.execute(
            "INSERT INTO run_input_files(role,original_path,sha256,content) VALUES(?,?,?,?)",
            ("receptor", "inputs/receptor", digest, receptor.read_bytes()),
        )
    (run_dir / "metadata" / "boundary.json").write_text(
        json.dumps({"analysis_inputs": []})
    )
    captured = {}
    service = SimpleNamespace(
        db_path=store.db_path("test-run"),
        metadata={"config_json": "{}"},
        analyze_interactions=lambda **kwargs: captured.update(kwargs) or {"ok": True},
    )

    dispatch_tool(service, "analyze_interactions", {"mol_id": "mol-1"}, isolated=True)
    assert captured["receptor"] == receptor
    assert captured["receptor_logical_name"] == "receptor"


def test_interaction_details_dispatches_as_read_only():
    captured = {}
    service = SimpleNamespace(
        get_interaction_details=lambda **kwargs: captured.update(kwargs) or {"records": []},
    )
    params = {
        "analysis_id": 7, "view": "occurrences", "protein_residue": "HIS295.A",
        "interaction": "HBAcceptor", "limit": 10,
    }
    assert dispatch_tool(service, "get_interaction_details", params, isolated=True) == {
        "records": [],
    }
    assert captured == params


def test_isolated_pose_tools_use_archived_protein_h(tmp_path, run_db, monkeypatch):
    store = _store_with_run(tmp_path, run_db)
    run_dir = store.run_dir("test-run")
    protein_h = run_dir / "inputs" / "analysis" / "protein_h.pdb"
    protein_h.parent.mkdir(parents=True)
    protein_h.write_text("ATOM hydrogenated\n")
    digest = hashlib.sha256(protein_h.read_bytes()).hexdigest()
    (run_dir / "metadata" / "boundary.json").write_text(json.dumps({
        "analysis_inputs": [{"logical_name": "protein_h.pdb", "sha256": digest}],
    }))
    captured = []
    monkeypatch.setattr(
        "crem_agent.tool_api.inspect_pose",
        lambda *args, **kwargs: captured.append((args, kwargs)) or {"kind": "summary"},
    )
    monkeypatch.setattr(
        "crem_agent.tool_api.get_pose_atoms",
        lambda *args, **kwargs: captured.append((args, kwargs)) or {"kind": "atoms"},
    )
    service = SimpleNamespace(
        db_path=store.db_path("test-run"), repo=object(),
        metadata={"config_json": "{}", "docking_score_direction": "minimize"},
    )

    assert dispatch_tool(
        service, "inspect_pose", {"mol_id": "mol-1"}, isolated=True
    ) == {"kind": "summary"}
    assert captured[-1][1]["protein"] == protein_h
    assert captured[-1][1]["protein_logical_name"] == "protein_h.pdb"
    assert captured[-1][1]["score_direction"] == "minimize"
    assert dispatch_tool(
        service, "get_pose_atoms", {"mol_id": "mol-1", "limit": 5}, isolated=True
    ) == {"kind": "atoms"}
    assert captured[-1][1]["protein"] == protein_h
    assert captured[-1][1]["limit"] == 5


def test_server_rejects_service_source_drift(tmp_path, run_db):
    store = _store_with_run(tmp_path, run_db)
    with connect(store.db_path("test-run")) as conn:
        conn.execute("UPDATE run_metadata SET tool_source_sha256=? WHERE id=1", ("0" * 64,))
    server = AgentRPCServer(tmp_path / "agent.sock", store, service_factory=AgentService)
    with pytest.raises(ConfigurationError, match="source differs"):
        server.dispatch({"run_id": "test-run", "tool": "summary", "params": {}})


def test_query_too_broad_rpc_error_preserves_safe_structured_details(tmp_path, run_db, monkeypatch):
    store = _store_with_run(tmp_path, run_db)
    server = AgentRPCServer(tmp_path / "agent.sock", store, service_factory=AgentService)
    details = {
        "elapsed_seconds": 1.0, "rows_returned": 0, "rows_discovered": 17,
        "truncated": True, "termination_reason": "timeout",
        "suggested_refinements": ["increase parameters.min_freq"],
    }

    def fail(_request):
        raise QueryTooBroadError("query exceeded limit", details=details)

    monkeypatch.setattr(server, "dispatch", fail)
    response = server.request_response({"run_id": "test-run", "tool": "query_compatible_fragments"})
    assert response == {
        "ok": False, "error": "QUERY_TOO_BROAD", "message": "query exceeded limit", "details": details,
    }


def test_all_tool_schemas_reject_unknown_and_missing_parameters():
    for tool, (required, _optional) in TOOL_PARAM_SCHEMAS.items():
        params = {name: None for name in required}
        with pytest.raises(ConfigurationError, match="unknown parameters"):
            validate_tool_params(tool, {**params, "unexpected_parameter": True})
        if required:
            with pytest.raises(ConfigurationError, match="missing required"):
                validate_tool_params(tool, {name: None for name in sorted(required)[1:]})


def test_typed_rpc_schema_covers_every_declared_tool_parameter():
    for tool, (required, optional) in TOOL_PARAM_SCHEMAS.items():
        assert set(TOOL_PARAM_TYPES.get(tool, {})) == required | optional


@pytest.mark.parametrize(("tool", "params", "field"), [
    ("record_open_iteration_checkpoint", {
        "iteration": {"iteration_id": 1}, "trigger": "CONTEXT_THRESHOLD", "state": {},
    }, "iteration"),
    ("query_compatible_fragments", {
        "operation": "grow", "smiles": "CC", "radius": 3, "replace_ids": ["not-an-id"],
    }, "replace_ids"),
    ("apply_multistep_path", {"steps": ["not-an-object"]}, "steps"),
    ("apply_multistep_path", {"steps": [{"operation": "grow", "radius": 3,
                                             "fragment_row_id": "wrong"}]}, "steps[1].fragment_row_id"),
])
def test_typed_rpc_boundary_rejects_wrong_field_types(tool, params, field):
    with pytest.raises(ConfigurationError, match=re.escape(f"{tool}.{field}")):
        validate_tool_params(tool, params)


def test_checkpoint_wrong_type_returns_actionable_rpc_error(tmp_path):
    server = AgentRPCServer(tmp_path / "agent.sock", RunStore(tmp_path / "runs"))
    response = server.request_response({
        "run_id": "not-created", "tool": "record_open_iteration_checkpoint",
        "params": {
            "iteration": {"iteration_id": 1}, "trigger": "CONTEXT_THRESHOLD", "state": {},
        },
    })
    assert response == {
        "ok": False, "error": "ConfigurationError",
        "message": "record_open_iteration_checkpoint.iteration must be integer",
    }


def test_inspect_fragment_requires_an_explicit_radius():
    with pytest.raises(ConfigurationError, match="missing required"):
        validate_tool_params("inspect_fragment", {"fragment_id": 1})
    with pytest.raises(InvalidArgumentsError, match="radius must be an integer"):
        validate_tool_params("inspect_fragment", {"fragment_id": 1, "radius": None})


@pytest.mark.parametrize("invalid_selection", [
    {"fragment_id": 1, "membership_row_id": 1},
    {"fragment_id": 1, "membership_row_id": 1, "rationale": 7},
    {"fragment_id": 1, "membership_row_id": 1, "rationale": "   "},
])
def test_seed_selection_nested_schema_returns_configuration_error(
        tmp_path, invalid_selection):
    server = AgentRPCServer(tmp_path / "agent.sock", RunStore(tmp_path / "runs"))
    response = server.request_response({
        "run_id": "not-created", "tool": "select_crem_seeds",
        "params": {"selections": [invalid_selection]},
    })
    assert response["ok"] is False
    assert response["error"] == "ConfigurationError"
    assert "fragment_id" in response["message"]
    assert "membership_row_id" in response["message"]
    assert "rationale" in response["message"]


@pytest.mark.parametrize("run_id", ["not-created", "", "../malformed"])
def test_unknown_or_invalid_run_id_returns_configuration_error(tmp_path, run_id):
    server = AgentRPCServer(tmp_path / "agent.sock", RunStore(tmp_path / "runs"))
    response = server.request_response({"run_id": run_id, "tool": "summary", "params": {}})
    assert response["ok"] is False
    assert response["error"] == "ConfigurationError"
    assert response["error"] != "InternalServiceError"
    if run_id == "not-created":
        assert response["message"] == "unknown run ID: not-created"


def test_isolated_service_rejects_sibling_run_before_loading_it(tmp_path):
    class Store:
        def db_path(self, _run_id):
            raise AssertionError("sibling run must not be opened")

    server = AgentRPCServer(
        tmp_path / "agent.sock", Store(), bound_run_id="run-a",
        management_token="m" * 43,
    )
    for tool, params in (("inspect_run_state", {}), ("start_iteration", {})):
        response = server.request_response({
            "run_id": "run-b", "tool": tool, "params": params,
            "session_token": "s" * 43,
        })
        assert response == {
            "ok": False, "error": "ConfigurationError",
            "message": "run ID is not available on this service socket",
        }


def test_private_agent_socket_keeps_its_parent_private(tmp_path):
    store = RunStore(tmp_path / "runs")
    for name in ("run-a", "run-b"):
        server = AgentRPCServer(tmp_path / name / "agent.sock", store, socket_mode=0o600)
        server._prepare_socket()
        assert server.socket_path.parent.stat().st_mode & 0o777 == 0o700


def test_removed_stereoisomer_api_is_not_exposed():
    assert "enumerate_stereoisomers" not in ALLOWED_TOOLS
    with pytest.raises(ConfigurationError, match="unknown or disallowed"):
        validate_tool_params("enumerate_stereoisomers", {"smiles": "CC(F)Cl"})
    with pytest.raises(ConfigurationError, match="unknown parameters"):
        validate_tool_params("submit_for_docking", {
            "iteration": 1, "hypothesis_id": None, "candidate_token": "token",
            "rationale": "x", "expected_effect": "y",
            "stereoisomer_smiles": "C[C@H](F)Cl",
        })
    with pytest.raises(ConfigurationError, match="assigned automatically"):
        validate_tool_params("apply_multistep_path", {
            "steps": [{"operation": "grow", "stereoisomer_smiles": "C[C@H](F)Cl"}],
        })


def test_candidate_properties_rejects_non_string_before_rdkit(run_db):
    with pytest.raises(InvalidArgumentsError, match="single SMILES string"):
        validate_tool_params("get_candidate_properties", {"smiles": ["CC", "CCC"]})

    store = _store_with_run(run_db.parent / "rpc", run_db)
    server = AgentRPCServer(run_db.parent / "agent.sock", store, service_factory=AgentService)
    response = server.request_response({
        "run_id": "test-run",
        "tool": "get_candidate_properties",
        "params": {"smiles": ["CC", "CCC"]},
    })
    assert response == {
        "ok": False,
        "error": "InvalidArguments",
        "message": "get_candidate_properties.smiles must be a single SMILES string",
    }


def test_boundary_parameter_schema_rejects_before_opening_run(tmp_path):
    server = AgentRPCServer(tmp_path / "agent.sock", RunStore(tmp_path / "runs"))
    with pytest.raises(ConfigurationError, match="unknown parameters"):
        server.dispatch({"run_id": "not-created", "tool": "export_readonly_snapshot",
                         "params": {"path": "/tmp/escape"}})


def test_unexpected_rpc_exception_is_logged_and_sanitized(tmp_path, monkeypatch, caplog, capsys):
    server = AgentRPCServer(tmp_path / "agent.sock", RunStore(tmp_path / "runs"))
    secret = "synthetic-management-capability-123456"

    class PrivateFailure(Exception):
        pass

    def fail(_request):
        raise PrivateFailure(f"management_token={secret}")

    monkeypatch.setattr(server, "dispatch", fail)
    with caplog.at_level("ERROR"):
        response = server.request_response({"run_id": "x", "tool": "summary", "params": {}})
    assert response == {"ok": False, "error": "InternalServiceError",
                        "message": "internal deterministic service error"}
    assert secret not in json.dumps(response)
    assert secret not in caplog.text
    assert "unhandled RPC failure" in caplog.text

    def fail_with_tool_error(_request):
        raise ConfigurationError("refresh_token=synthetic-refresh-123456")

    monkeypatch.setattr(server, "dispatch", fail_with_tool_error)
    response = server.request_response({"run_id": "x", "tool": "summary", "params": {}})
    assert response["error"] == "ConfigurationError"
    assert "synthetic-refresh-123456" not in json.dumps(response)
    captured = capsys.readouterr()
    assert secret not in captured.out + captured.err
    assert "synthetic-refresh-123456" not in captured.out + captured.err


def test_docking_backend_failure_is_persisted_with_private_diagnostics(
    tmp_path, run_db, monkeypatch, capsys,
):
    store = _store_with_run(tmp_path, run_db)
    server = AgentRPCServer(tmp_path / "agent.sock", store, service_factory=AgentService)
    secrets = (
        "provider_access_token=synthetic-access-123456",
        "refresh_token=synthetic-refresh-123456",
        "api_key=synthetic-api-123456",
        "Authorization: Bearer synthetic-auth-123456",
        "session_token=synthetic-session-123456",
        "mutation_capability=synthetic-mutation-123456",
        "management_token=synthetic-management-123456",
        "Cookie: session=synthetic-cookie-123456",
    )

    def fail(*_args, **_kwargs):
        try:
            raise RuntimeError(
                "precise protonation failure /private/model password=hunter2\n"
                + "\n".join(secrets)
            )
        except RuntimeError as cause:
            raise DockingBackendError(
                "Docking backend failed during protonation selection.",
                stage="protonation-selection", incident_id="b" * 32, backend="qvina",
            ) from cause

    monkeypatch.setattr("crem_agent.server.dispatch_tool", fail)
    response = server.request_response({
        "run_id": "test-run", "tool": "dock_seeds", "params": {},
    })

    assert response == {
        "ok": False,
        "error": "DockingBackendError",
        "message": "Docking backend failed during protonation selection.",
        "details": {
            "stage": "protonation-selection", "retryable": False,
            "incident_id": "b" * 32,
        },
    }
    diagnostic_path = store.db_path("test-run").parent / "logs" / "backend-errors.log"
    diagnostic = diagnostic_path.read_text()
    assert "incident_id=" + "b" * 32 in diagnostic
    assert "stage=protonation-selection backend=qvina" in diagnostic
    assert "exception_type=RuntimeError" in diagnostic
    assert "precise protonation failure /private/model" in diagnostic
    assert "Traceback (most recent call last)" in diagnostic
    assert "hunter2" not in diagnostic
    for secret in secrets:
        assert secret.split("synthetic-", 1)[1] not in diagnostic
        assert secret.split("synthetic-", 1)[1] not in json.dumps(response)
    captured = capsys.readouterr()
    assert "synthetic-" not in captured.out + captured.err
    assert "password=REDACTED" in diagnostic
    assert diagnostic_path.stat().st_mode & 0o777 == 0o600


def test_safe_import_rejects_fifo_without_blocking(tmp_path):
    fifo = tmp_path / "input.fifo"
    os.mkfifo(fifo)
    started = time.monotonic()
    with pytest.raises(ConfigurationError, match="regular file"):
        _copy_regular(fifo, tmp_path / "copied")
    assert time.monotonic() - started < 1


def test_safe_open_reads_the_opened_inode_after_path_replacement(tmp_path):
    source = tmp_path / "input.dat"
    source.write_bytes(b"trusted")
    fd, _resolved, _info = _open_regular_readonly(source)
    replacement = tmp_path / "replacement.dat"
    replacement.write_bytes(b"changed")
    os.replace(replacement, source)
    try:
        assert os.read(fd, 64) == b"trusted"
    finally:
        os.close(fd)


def test_docking_archive_rejects_unresolved_bare_executable(tmp_path, monkeypatch):
    config = tmp_path / "dock.yml"
    config.write_text("script_file: definitely-missing\n")
    inputs = tmp_path / "owned"
    inputs.mkdir()
    monkeypatch.setattr("crem_agent.boundary.shutil.which", lambda _name: None)
    with pytest.raises(ConfigurationError, match="not available on PATH"):
        RunStore._archive_docking_config(config, inputs / "config.yml", inputs, "gnina")


def test_server_docking_archives_target_files_and_rejects_mutable_cwd(tmp_path):
    model = tmp_path / "target-model.bin"
    model.write_bytes(b"model")
    config = tmp_path / "server.yml"
    config.write_text(
        "script_file: registry.example/dock@sha256:" + "a" * 64 + "\n"
        "init_server:\n"
        f"  model: {model}\n"
    )
    inputs = tmp_path / "owned"
    inputs.mkdir()
    dependencies = RunStore._archive_docking_config(
        config, inputs / "config.yml", inputs, "server"
    )
    import yaml
    archived = yaml.safe_load((inputs / "config.yml").read_text())
    assert Path(archived["init_server"]["model"]).parent == Path(".")
    assert (inputs / archived["init_server"]["model"]).read_bytes() == b"model"
    assert dependencies[0]["dependency_kind"] == "OCI_IMAGE"

    config.write_text(
        "script_file: registry.example/dock@sha256:" + "a" * 64 + "\n"
        f"server_cwd: {tmp_path}\n"
    )
    with pytest.raises(ConfigurationError, match="server_cwd"):
        RunStore._archive_docking_config(config, inputs / "other.yml", inputs, "server")


def test_unix_socket_round_trip_and_restart(tmp_path, run_db):
    store = _store_with_run(tmp_path, run_db)
    socket_path = tmp_path / "agent.sock"
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.bind(str(tmp_path / "probe.sock"))
    except PermissionError:
        pytest.skip("Unix-domain socket creation is blocked by the test sandbox")
    finally:
        probe.close()
        (tmp_path / "probe.sock").unlink(missing_ok=True)

    def one_lifecycle():
        server = AgentRPCServer(socket_path, store, allowed_uids={os.getuid()}, service_factory=AgentService)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        for _ in range(100):
            if socket_path.exists():
                break
            threading.Event().wait(0.01)
        assert stat_is_socket(socket_path)
        result = call(socket_path, "test-run", "get_budget_status", {})
        assert result["maximum"] == 3
        server.shutdown()
        thread.join(timeout=5)
        assert not thread.is_alive()

    one_lifecycle()
    one_lifecycle()


def test_query_limit_error_survives_unix_socket_round_trip(tmp_path, run_db, monkeypatch):
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.bind(str(tmp_path / "probe.sock"))
    except PermissionError:
        pytest.skip("Unix-domain socket creation is blocked by the test sandbox")
    finally:
        probe.close()
        (tmp_path / "probe.sock").unlink(missing_ok=True)
    store = _store_with_run(tmp_path, run_db)
    socket_path = tmp_path / "agent.sock"
    server = AgentRPCServer(socket_path, store, allowed_uids={os.getuid()}, service_factory=AgentService)
    details = {"termination_reason": "timeout", "rows_returned": 0, "truncated": True}

    def fail(_request):
        raise QueryTooBroadError("query timed out", details=details)

    monkeypatch.setattr(server, "dispatch", fail)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    for _ in range(100):
        if socket_path.exists():
            break
        threading.Event().wait(0.01)
    try:
        with pytest.raises(QueryTooBroadError) as captured:
            call(socket_path, "test-run", "query_compatible_fragments", {})
        assert captured.value.details == details
    finally:
        server.shutdown()
        thread.join(timeout=5)


def test_docking_backend_error_survives_unix_socket_round_trip(tmp_path, run_db, monkeypatch):
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.bind(str(tmp_path / "probe.sock"))
    except PermissionError:
        pytest.skip("Unix-domain socket creation is blocked by the test sandbox")
    finally:
        probe.close()
        (tmp_path / "probe.sock").unlink(missing_ok=True)
    store = _store_with_run(tmp_path, run_db)
    socket_path = tmp_path / "agent.sock"
    server = AgentRPCServer(socket_path, store, allowed_uids={os.getuid()}, service_factory=AgentService)

    def fail(_request):
        raise DockingBackendError(
            "Docking backend failed during molecule selection.",
            stage="molecule-selection",
            incident_id="a" * 32,
        )

    monkeypatch.setattr(server, "dispatch", fail)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    for _ in range(100):
        if socket_path.exists():
            break
        threading.Event().wait(0.01)
    try:
        with pytest.raises(DockingBackendError) as captured:
            call(socket_path, "test-run", "dock_pending", {"iteration": 1})
        assert str(captured.value) == "Docking backend failed during molecule selection."
        assert captured.value.details == {
            "stage": "molecule-selection",
            "retryable": False,
            "incident_id": "a" * 32,
        }
    finally:
        server.shutdown()
        thread.join(timeout=5)


def stat_is_socket(path: Path) -> bool:
    import stat
    return path.exists() and stat.S_ISSOCK(path.stat().st_mode)


def test_potential_rpc_records_correlated_operator_events_without_state_changes(tmp_path, run_db, monkeypatch):
    from crem_agent import potential_telemetry
    from crem_agent.crem_adapter import CReMDatabase

    store = _store_with_run(tmp_path, run_db)
    db = store.db_path("test-run")
    with connect(db) as conn:
        conn.execute("UPDATE run_metadata SET config_json=?", (json.dumps({
            "search_strategy": {"mode": "original", "transformation_potential": True},
        }),))
    server = AgentRPCServer(tmp_path / "agent.sock", store, service_factory=AgentService)
    launched = []

    def count(self, operation, smiles, radius, **kwargs):
        launched.append((operation, smiles, radius))
        return {"status": "truncated", "complete": False, "occurrence_count": 10,
                "effective_parameters": {"min_atoms": 1}, "elapsed_seconds": 0.1}

    monkeypatch.setattr(CReMDatabase, "transformation_potential", count)
    request = {"run_id": "test-run", "tool": "get_transformation_potential",
               "params": {"operation": "grow", "smiles": "CCO", "radius": 3}}
    before = db.read_bytes()
    result = server.dispatch(request)
    journal = db.with_name(db.name + ".transformation-potential.jsonl")
    records = [json.loads(row) for row in journal.read_text().splitlines()]
    assert [r["event"] for r in records] == ["started", "finished"]
    assert all(r["query_id"] == result["query_id"] for r in records)
    assert records[0]["run_id"] == "test-run"
    assert records[0]["iteration_id"] is records[0]["phase"] is records[0]["session_id"] is None
    assert records[1]["occurrence_count"] == 10
    assert db.read_bytes() == before
    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(CReMDatabase, "transformation_potential", interrupt)
        with pytest.raises(KeyboardInterrupt):
            server.dispatch(request)
    server = AgentRPCServer(tmp_path / "agent.sock", store, service_factory=AgentService)
    resumed = server.dispatch(request)
    records = [json.loads(row) for row in journal.read_text().splitlines()]
    assert [r["event"] for r in records] == ["started", "finished", "started", "started", "finished"]
    assert records[2]["query_id"] not in {result["query_id"], resumed["query_id"]}
    assert records[-1]["query_id"] == resumed["query_id"]

    intact = journal.read_bytes()
    journal.write_bytes(intact + b'{"event":')
    assert "partial trailing record" in server.request_response(request)["message"]
    assert journal.read_bytes() == intact + b'{"event":'
    journal.write_bytes(intact)
    journal.chmod(0o644)
    assert "private regular journal" in server.request_response(request)["message"]
    journal.chmod(0o600)
    def worker_io_failure(*args, **kwargs):
        raise OSError("worker failed")
    with monkeypatch.context() as patch:
        patch.setattr(CReMDatabase, "transformation_potential", worker_io_failure)
        response = server.request_response(request)
        assert response["error"] == "InternalServiceError"
        assert json.loads(journal.read_text().splitlines()[-1])["status"] == "OSError"
    monkeypatch.setattr(potential_telemetry, "MAX_JOURNAL_BYTES", 1)
    assert "capacity reached" in server.request_response(request)["message"]
    assert len(launched) == 2


def test_potential_rpc_journal_requires_strict_json(tmp_path, run_db, monkeypatch):
    from crem_agent.crem_adapter import CReMDatabase

    store = _store_with_run(tmp_path, run_db)
    db = store.db_path("test-run")
    with connect(db) as conn:
        conn.execute("UPDATE run_metadata SET config_json=?", (json.dumps({
            "search_strategy": {"mode": "original", "transformation_potential": True},
        }),))
    server = AgentRPCServer(tmp_path / "agent.sock", store, service_factory=AgentService)
    launched = []
    outcome = {"status": "complete", "complete": True, "occurrence_count": 0,
               "truncated": False, "elapsed_seconds": 0.125}

    def count(self, operation, smiles, radius, *, parameters, **kwargs):
        launched.append(parameters)
        return outcome

    def reject_constant(value):
        pytest.fail(f"nonfinite JSON constant in journal: {value}")

    monkeypatch.setattr(CReMDatabase, "transformation_potential", count)
    request = {"run_id": "test-run", "tool": "get_transformation_potential",
               "params": {"operation": "grow", "smiles": "CCO", "radius": 3,
                          "parameters": {"mw": {"range": [1.25, 20.5]}}}}
    journal = db.with_name(db.name + ".transformation-potential.jsonl")
    before_db = db.read_bytes()
    initial = server.dispatch(request)
    assert initial["occurrence_count"] == 0 and initial["complete"]
    intact = journal.read_bytes()

    # The RPC parser rejects explicit Infinity/NaN, but a JSON exponent can
    # overflow when converted to a Python float.
    wire = io.BytesIO(json.dumps(request).replace("20.5", "1e309").encode() + b"\n")
    invalid_requests = [recv_message(SimpleNamespace(recv=wire.read))]
    for invalid in (float("inf"), float("-inf"), float("nan"), object()):
        invalid_requests.append({**request, "params": {**request["params"], "parameters": {
            "mw": {"range": [1.25, invalid]},
        }}})
    for invalid in invalid_requests:
        response = server.request_response(invalid)
        assert response["ok"] is False and response["error"] == "InvalidArguments"
        assert journal.read_bytes() == intact
    assert launched == [request["params"]["parameters"]]

    invalid_outcomes = [
        {**outcome, "elapsed_seconds": value}
        for value in (float("inf"), float("-inf"), float("nan"), object())
    ]
    for outcome in [*invalid_outcomes, None]:
        before_finish = journal.read_bytes()
        response = server.request_response(request)
        assert response["ok"] is False and response["error"] == "StateError"
        assert "serialize the finished record" in response["message"]
        lines = journal.read_bytes().removeprefix(before_finish).splitlines()
        assert len(lines) == 1
        start = json.loads(lines[0], parse_constant=reject_constant)
        assert start["event"] == "started" and start["query_id"] in response["message"]

    outcome = {"status": "truncated", "complete": False, "occurrence_count": 50_000,
               "truncated": True, "elapsed_seconds": 0.25}
    capped = server.dispatch(request)
    assert capped["occurrence_count"] == 50_000 and capped["truncated"]
    outcome.update(status="timeout", complete=False, occurrence_count=None, truncated=False)
    unavailable = server.dispatch(request)
    assert unavailable["status"] == "timeout" and unavailable["occurrence_count"] is None
    records = [json.loads(line, parse_constant=reject_constant) for line in journal.read_bytes().splitlines()]
    finished = {record["query_id"]: record["occurrence_count"]
                for record in records if record["event"] == "finished"}
    assert finished == {initial["query_id"]: 0, capped["query_id"]: 50_000,
                        unavailable["query_id"]: None}
    assert db.read_bytes() == before_db
