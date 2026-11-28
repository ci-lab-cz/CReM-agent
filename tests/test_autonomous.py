import io
import json
import os
import signal
from pathlib import Path
from types import SimpleNamespace

import pytest

from crem_agent import autonomous
from crem_agent.autonomous import (
    AutonomousConfig, AutonomousRunner, _child_environment, _contract,
    _load_state, _load_template, _render_contract_template, _render_template,
    _sanitize_event, _session_id_from_event, local_run_id,
    summarize_provider_usage,
)
from crem_agent.cli import main as cli_main
from crem_agent.errors import ConfigurationError, StateError
from crem_agent.tool_api import ALLOWED_TOOLS
from crem_agent.util import source_tree_sha256


def _environment(tmp_path):
    prefix = tmp_path / "analysis"
    (prefix / "bin").mkdir(parents=True)
    (prefix / "bin" / "python").write_text("python")
    codex = tmp_path / "codex"
    client = tmp_path / "crem-agent"
    codex.write_text("codex")
    client.write_text("client")
    return prefix, codex, client


def _active_state(model="gpt-test"):
    return {
        "stopped": False, "agent_model": model, "seeds": 0,
        "budget": {"remaining": 10}, "latest_iteration": None,
    }


def test_child_environment_is_allowlisted_and_uses_analysis_python(tmp_path, monkeypatch):
    prefix, _codex, _client = _environment(tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-be-inherited")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "must-not-be-inherited")
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "must-not-be-inherited")
    monkeypatch.setenv("ARBITRARY_PARENT_VALUE", "must-not-be-inherited")
    monkeypatch.setenv("CREM_AGENT_MANAGEMENT_TOKEN", "must-not-be-inherited")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/workspace/home/.claude")
    environment = _child_environment(prefix)
    assert "OPENAI_API_KEY" not in environment
    assert "ANTHROPIC_API_KEY" not in environment
    assert "CLAUDE_CODE_USE_BEDROCK" not in environment
    assert "ARBITRARY_PARENT_VALUE" not in environment
    assert "CREM_AGENT_MANAGEMENT_TOKEN" not in environment
    assert environment["PATH"].split(":", 1)[0] == str(prefix / "bin")
    assert environment["CONDA_PREFIX"] == str(prefix)
    assert environment["CLAUDE_CONFIG_DIR"] == "/workspace/home/.claude"


def test_isolated_child_environment_does_not_prepend_agent_writable_path(tmp_path, monkeypatch):
    prefix, _codex, _client = _environment(tmp_path)
    monkeypatch.setenv("CREM_AGENT_FILESYSTEM_ISOLATED", "1")
    monkeypatch.setenv("PATH", "/workspace/tool/bin:/usr/bin:/workspace/analysis-env/bin")
    environment = _child_environment(prefix)
    assert environment["PATH"] == "/workspace/tool/bin:/usr/bin:/workspace/analysis-env/bin"


def test_runner_capability_is_consumed_and_used_only_for_management_calls(
        tmp_path, monkeypatch):
    prefix, codex, client = _environment(tmp_path)
    token = "m" * 43
    protected = []
    calls = []
    monkeypatch.setenv("CREM_AGENT_MANAGEMENT_TOKEN", token)
    monkeypatch.setattr(
        "crem_agent.autonomous._make_process_nondumpable", lambda: protected.append(True)
    )
    monkeypatch.setattr("crem_agent.autonomous.shutil.which",
                        lambda name: str(client) if name == "crem-agent" else None)
    monkeypatch.setattr(
        "crem_agent.autonomous.rpc_call",
        lambda socket, run, tool, params, **kwargs:
            calls.append((tool, kwargs.get("management_token"))) or {"ok": True},
    )
    runner = AutonomousRunner(AutonomousConfig(
        run_id="run-1", model="gpt-test", workspace=tmp_path / "workspace",
        analysis_prefix=prefix, codex_executable=codex,
    ))

    runner._tool_call("register_provider_session", {
        "session_id": "session-auth-0001", "provider": "codex", "model": "gpt-test",
    })
    runner._tool_call("inspect_run_state", {})

    assert protected == [True]
    assert "CREM_AGENT_MANAGEMENT_TOKEN" not in os.environ
    assert "CREM_AGENT_MANAGEMENT_TOKEN" not in runner.environment
    assert calls == [("register_provider_session", token), ("inspect_run_state", None)]


def test_autonomous_config_preserves_original_positional_field_order(tmp_path):
    config = AutonomousConfig("run-1", tmp_path / "agent.sock", "gpt-test")
    assert config.agent == "codex"
    assert config.model == "gpt-test"


def test_local_run_id_is_stable_and_path_specific(tmp_path):
    first = local_run_id(tmp_path / "replica.db")
    assert first == local_run_id(tmp_path / "replica.db")
    assert first != local_run_id(tmp_path / "other" / "replica.db")
    assert first.startswith("local-replica-")


def _flat(text: str) -> str:
    """Collapse wrapping so assertions test meaning, not line breaks."""
    return " ".join(text.split())


def test_contract_preserves_scientific_autonomy(tmp_path):
    """The central principles must survive any compression of the contract."""
    contract = _flat(_contract("run-1", "crem-agent call --run run-1", tmp_path))

    # The agent owns the scientific decisions.
    assert "sole molecular-search policy" in contract
    for choice in ("parents", "atom sites", "CReM operations", "compatible fragments",
                   "exploration/exploitation", "ProLIF", "hypotheses"):
        assert choice in contract
    assert "The infrastructure must not make your scientific choices." in contract
    assert "propose fragment row IDs directly" in contract
    assert "or methods you invent" in contract
    assert f"{tmp_path}/bin/python" in contract
    assert f"{tmp_path}/bin/python -m pip" in contract
    assert "unqualified `python` or `pip` may resolve to system tools" in contract

    # The deterministic layer owns validation, not selection.
    assert "The deterministic service owns validation, never selection." in contract
    assert "must use a server candidate token" in contract
    assert "Do not enumerate or override stereochemistry." in contract
    assert "Never directly write or replace the authoritative run database" in contract
    assert "never use a custom script to bypass a typed service mutation" in contract
    assert "Do not invent docking results" in contract

    # Evidence-driven, target-informed search.
    assert "Before selecting, inspect the target, docking box" in contract
    assert "diverse, testable target-binding hypotheses" in contract
    assert "no credible target-binding or elaboration hypothesis" in contract
    assert "after each batch, compare outcomes and inspect poses" in contract
    assert "including worse or null results where informative" in contract
    assert "Preserve useful parent interactions" in contract
    assert "keep exploring when evidence is weak" in contract

    # All four CReM operations remain available and hypothesis-driven.
    for operation in ("`grow`", "`mutate`", "`link`", "`make_cycle`"):
        assert operation in contract
    assert "Do not impose an operation quota" in contract
    assert "local negative evidence" in contract
    assert "merely to increase molecular size, rigidity, or complexity" in contract
    assert "within the run's constraints" in contract
    assert "inspect_run_state.crem_constraints" in contract
    assert "never override them" in contract
    assert "may exceed the configured physicochemical limits" in contract
    assert "only the concrete endpoint selected for docking must pass those hard limits" in contract

    # Docking evidence is not measured activity.
    assert "not measured binding affinities" in contract
    assert "A score difference alone cannot confirm" in contract
    assert "Never negate or reinterpret raw scores yourself" in contract
    assert "says nothing about the protein" in contract
    assert "cannot alter the frozen docking protocol" in contract
    assert "Compare results with their recorded parents" in contract
    assert "Do not infer a general SAR from one or two analogues" in contract
    assert "Predictions are prioritization evidence" in contract

    # Bounded context and persistent scientific state.
    assert "Keep evidence gathering bounded and decision-directed" in contract
    assert "routinely print complete fragment tables" in contract
    assert "Do not print the complete manifest" in contract
    assert "conversational memory is not authoritative" in contract
    assert "record only those that materially influence the search" in contract

    # Strict rollover and no premature termination.
    assert "session_rollover_required" in contract
    assert "verify its reported hash" in contract
    assert "do not end this Codex turn while the run remains active" in contract
    assert "requested completion target, not merely a ceiling" in contract
    assert "Never call `stop_run` merely because an operation" in contract
    assert "current authoritative handoff" in contract
    assert "recover strategy from its latest state snapshot" not in contract


def test_contract_states_no_valid_actions_as_a_principle_not_a_checklist(tmp_path):
    """Stop-gating must not become an infrastructure-prescribed search recipe."""
    contract = _flat(_contract("run-1", "crem-agent call --run run-1", tmp_path))

    assert "strong claim about the complete currently accessible search space" in contract
    assert "no candidates are pending" in contract
    assert "multiple parents, sites, operations, radii, and query refinements" in contract
    assert "Failure of a few guessed combinations is insufficient" in contract
    assert "Record the search breadth you attempted" in contract
    assert "not scientifically credible" in contract
    # The former deterministic checklist must not reappear.
    assert "at least five chemically distinct" not in contract
    assert "both grow and mutate where chemically applicable" not in contract


def test_local_dev_contract_keeps_database_mutations_on_typed_tools(tmp_path):
    contract = _flat(_contract(
        "run-1", "crem-agent call --local-dev --db run.sqlite", tmp_path,
        execution_boundary=_load_template("local_dev_boundary"),
    ))

    assert "every authoritative mutation only with the typed command prefix" in contract
    assert "For unrestricted SQL analysis, open the authoritative database read-only" in contract
    assert "own copy" not in contract


def test_contract_delegates_api_mechanics_to_the_manifest(tmp_path, monkeypatch):
    """Operational detail belongs in the manifest the agent queries on demand."""
    prefix, codex, client = _environment(tmp_path)
    monkeypatch.setattr("crem_agent.autonomous.shutil.which",
                        lambda item: str(client) if item == "crem-agent" else None)
    runner = AutonomousRunner(AutonomousConfig(
        run_id="run-1", model="gpt-test", workspace=tmp_path / "workspace",
        analysis_prefix=prefix, codex_executable=codex,
    ))
    contract = _flat(runner._write_contract())
    tools = json.loads((runner.workspace / "tool-manifest.json").read_text())["tools"]

    relocated = {
        "min_freq, not min_frequency": "query_compatible_fragments",
        "never transfer a row ID to another site or parent": "query_compatible_fragments",
        "are different identifiers": "apply_crem_operation",
        "idempotent retry of the identical request": "apply_crem_operation",
        "each step operates on the exact selected product": "apply_multistep_path",
        "second_source_id": "apply_multistep_path",
        "seed-radius query_seed_fragments result": "select_crem_seeds",
        "seeding does not need it": "inspect_fragment",
        "missing_seeds to size the initial": "inspect_run_state",
        "smaller better for minimize": "list_best_molecules",
        "DockingBackendError with retryable false": "dock_pending",
        "an empty pre-docking call is rejected": "dock_pending",
        "current_strategy and next_step_priorities": "finish_iteration",
        # The contract still names the status; only its explanation moved.
        "deterministically selected graph isomorphism": "inspect_pose",
        "separate index spaces": "inspect_pose",
    }
    for phrase, tool in relocated.items():
        assert phrase.casefold() in tools[tool]["notes"].casefold(), (phrase, tool)
        assert phrase.casefold() not in contract.casefold(), phrase

    # The contract keeps the pointer to the manifest and the payload convention.
    assert "`tool-manifest.json` holds every tool's exact fields" in contract
    assert "--json-file FILE" in contract

def test_contract_template_rejects_unknown_or_missing_placeholders():
    values = {
        "RUN_ID": "run-1",
        "CALL_PREFIX": "crem-agent call --run run-1",
        "ANALYSIS_PREFIX": "/workspace/analysis-env",
        "AGENT_NAME": "Codex",
        "EXECUTION_BOUNDARY": "",
        "ANALYSIS_INPUTS": "",
    }
    with pytest.raises(ConfigurationError, match="unknown placeholders"):
        _render_contract_template("{{RUN_ID}} {{UNEXPECTED}}", values)
    with pytest.raises(ConfigurationError, match="missing placeholders"):
        _render_contract_template("{{RUN_ID}}", values)
    valid = " ".join(f"{{{{{name}}}}}" for name in values)
    for bad in ("{{TYPO2}}", "{{lowercase}}"):
        with pytest.raises(ConfigurationError, match="unknown placeholders"):
            _render_contract_template(f"{valid} {bad}", values)
    for bad in ("{{}}", "{{BROKEN"):
        with pytest.raises(ConfigurationError, match="malformed placeholder syntax"):
            _render_contract_template(f"{valid} {bad}", values)


def test_contract_template_replaces_all_declared_placeholders(tmp_path):
    contract = _contract(
        "run-1", "crem-agent call --run run-1", tmp_path,
        execution_boundary="boundary", analysis_inputs="inputs",
    )
    assert "{{" not in contract
    assert "run-1" in contract
    assert "boundary" in contract
    assert "inputs" in contract


def test_source_hash_includes_contract_template(tmp_path):
    source = tmp_path / "source"
    template = source / "src" / "crem_agent" / "templates" / "contract.md"
    template.parent.mkdir(parents=True)
    (source / "pyproject.toml").write_text("[project]\nname = 'fixture'\n")
    (source / "src" / "crem_agent" / "module.py").write_text("VALUE = 1\n")
    template.write_text("first\n")
    first = source_tree_sha256(source)
    template.write_text("second\n")
    assert source_tree_sha256(source) != first


def test_all_provider_instruction_fragments_are_packaged_and_renderable():
    expected = {
        "local_dev_boundary": {},
        "isolated_boundary": {},
        "protein_h_input": {"PROTEIN_H_PATH": "/workspace/inputs/protein_h.pdb"},
        "active_site_input": {"ACTIVE_SITE_PATH": "/workspace/inputs/active_site.pdb"},
        "rollover_prompt": {"CALL_PREFIX": "crem-agent call --run test",
                            "MANIFEST_PATH": "/workspace/work/tool-manifest.json"},
        "resume_prompt": {},
    }
    for name, values in expected.items():
        rendered = _render_template(_load_template(name), values)
        assert rendered.strip()
        assert "{{" not in rendered and "}}" not in rendered


def _mount_analysis_inputs(tmp_path, monkeypatch, *names) -> str:
    """Emulate the read-only sandbox analysis mount and its advertised environment."""
    root = tmp_path / "inputs" / "analysis"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("crem_agent.autonomous.SANDBOX_ANALYSIS_ROOT", str(root))
    variables = {
        "protein_h.pdb": "CREM_AGENT_PROTEIN_H_PATH",
        "active_site.pdb": "CREM_AGENT_ACTIVE_SITE_PATH",
    }
    for name in names:
        (root / name).write_text("ATOM\n")
        monkeypatch.setenv(variables[name], f"{root}/{name}")
    return str(root)


def test_isolated_contract_uses_only_logical_paths(tmp_path, monkeypatch):
    prefix, codex, client = _environment(tmp_path)
    monkeypatch.setenv("CREM_AGENT_FILESYSTEM_ISOLATED", "1")
    # The production mount the contract advertises; the test emulates it below.
    assert autonomous.SANDBOX_ANALYSIS_ROOT == "/workspace/inputs/analysis"
    root = _mount_analysis_inputs(
        tmp_path, monkeypatch, "protein_h.pdb", "active_site.pdb"
    )
    monkeypatch.setattr("crem_agent.autonomous.shutil.which",
                        lambda name: str(client) if name == "crem-agent" else None)
    runner = AutonomousRunner(AutonomousConfig(
        run_id="run-1", socket_path=Path("/workspace/service/agent.sock"),
        model="gpt-test", workspace=tmp_path / "workspace",
        analysis_prefix=prefix, codex_executable=codex,
    ))
    contract = _flat(runner._write_contract())
    assert "/workspace/run.sqlite3" in contract
    assert "/workspace/crem-db/v2.db" in contract
    assert f"{root}/protein_h.pdb" in contract
    assert f"{root}/active_site.pdb" in contract
    assert "call `analyze_interactions` without a" in contract
    # Both archived analysis inputs are lazy context, not automatic pose data.
    assert contract.count("not loaded into provider context automatically") == 2
    assert "cannot replace the frozen receptor" in contract
    assert "development_db" not in contract
    manifest = json.loads((runner.workspace / "tool-manifest.json").read_text())
    assert "export_readonly_snapshot" not in manifest["tools"]
    assert "exactly one SMILES string" in manifest["tools"]["get_candidate_properties"]["notes"]
    assert "scope is IN_RUN or POSTHOC" in manifest["tools"]["apply_crem_operation"]["notes"]
    assert "automatically uses" in manifest["tools"]["analyze_interactions"]["notes"]
    assert "rather than raw occurrences" in manifest["tools"]["analyze_interactions"]["notes"]
    assert "without recalculation" in manifest["tools"]["get_interaction_details"]["notes"]
    assert "without ranking" in manifest["tools"]["get_interaction_details"]["notes"]
    assert "without atom coordinates" in manifest["tools"]["inspect_pose"]["notes"]
    assert "capped at 100" in manifest["tools"]["get_pose_atoms"]["notes"]
    assert (
        "exact queried parent"
        in manifest["tools"]["query_compatible_fragments"]["notes"]
    )
    assert (
        "SUPPORTED, REFUTED, INCONCLUSIVE, or ABANDONED"
        in manifest["tools"]["conclude_hypothesis"]["notes"]
    )
    assert "second_source_id" in manifest["tools"]["apply_multistep_path"]["notes"]
    assert (
        "reason must be DUPLICATE, PHYSICOCHEM_FILTER"
        in manifest["tools"]["record_rejection"]["notes"]
    )
    assert "submit the complete intended batch" in manifest["tools"]["dock_pending"]["notes"]
    assert "search_session_history" in manifest["tools"]
    assert "get_session_history_page" in manifest["tools"]
    assert "archive_provider_event" not in manifest["tools"]
    assert "get_provider_usage" not in manifest["tools"]
    assert "register_provider_session" not in manifest["tools"]


def test_session_id_is_only_accepted_from_start_event():
    session_id = "0199aabb-1234-5678-9abc-0123456789ab"
    assert _session_id_from_event({"type": "thread.started", "thread_id": session_id}) == session_id
    assert _session_id_from_event({"type": "item.completed", "thread_id": session_id}) is None
    assert _session_id_from_event({"type": "system", "subtype": "init",
                                   "session_id": session_id}) == session_id


def test_codex_event_log_sanitizes_authentication_material():
    safe = _sanitize_event({
        "authorization": "Bearer abcdefghijklmnopqrstuvwxyz",
        "message": "accidentally printed sk-abcdefghijklmnopqrstuvwxyz",
        "error_repr": repr(RuntimeError(
            "failure\nmanagement_token=synthetic-management-123456"
            "\nCookie: session=synthetic-cookie-123456"
        )),
        "candidate_token": "scientific-token-is-not-an-auth-field",
    })
    assert safe["authorization"] == "REDACTED"
    assert "sk-" not in safe["message"]
    assert "synthetic-management-123456" not in safe["error_repr"]
    assert "synthetic-cookie-123456" not in safe["error_repr"]
    assert safe["candidate_token"] == "scientific-token-is-not-an-auth-field"


def test_claude_usage_summary_uses_one_terminal_result_per_session(tmp_path):
    event_log = tmp_path / "claude-events.jsonl"
    records = [
        {"event": {"type": "assistant", "session_id": "session-1", "request_id": "request-1", "message": {
            "role": "assistant", "usage": {
                "input_tokens": 200, "cache_creation_input_tokens": 300,
                "cache_read_input_tokens": 500, "output_tokens": 700,
            },
        }}},
        {"event": {"type": "result", "session_id": "session-1", "num_turns": 3, "usage": {
            "input_tokens": 2, "cache_creation_input_tokens": 3,
            "cache_read_input_tokens": 5, "output_tokens": 7,
        }, "total_cost_usd": 0.25}},
        # Identical terminal duplicates are counted only once.
        {"event": {"type": "result", "session_id": "session-1", "num_turns": 3, "usage": {
            "input_tokens": 2, "cache_creation_input_tokens": 3,
            "cache_read_input_tokens": 5, "output_tokens": 7,
        }, "total_cost_usd": 0.25}},
        {"event": {"type": "result", "session_id": "session-2", "num_turns": 4, "usage": {
            "input_tokens": 11, "cache_creation": {
                "ephemeral_1h": {"input_tokens": 13},
            }, "cache_read_input_tokens": 17, "output_tokens": 19,
        }, "total_cost_usd": 0.75}},
    ]
    event_log.write_text("".join(json.dumps(record) + "\n" for record in records))

    assert summarize_provider_usage(event_log, "claude") == {
        "provider": "claude", "status": "COMPLETE", "complete": True,
        "sessions_count": 2, "records": 2, "missing_terminal_sessions": 0,
        "conflicting_terminal_sessions": 0, "input_tokens": 13,
        "cache_write_tokens": 16, "cache_read_tokens": 22, "output_tokens": 26,
        "reasoning_output_tokens": 0, "listed_cost_usd": 1.0,
    }


def test_claude_usage_summary_reports_missing_and_conflicting_terminal_results(tmp_path):
    event_log = tmp_path / "claude-events.jsonl"
    records = [
        {"event": {"type": "assistant", "session_id": "session-missing", "message": {
            "role": "assistant", "usage": {"output_tokens": 999},
        }}},
        {"event": {"type": "result", "session_id": "session-conflict", "num_turns": 2, "usage": {
            "input_tokens": 2, "output_tokens": 3,
        }}},
        {"event": {"type": "result", "session_id": "session-conflict", "num_turns": 2, "usage": {
            "input_tokens": 2, "output_tokens": 4,
        }}},
    ]
    event_log.write_text("".join(json.dumps(record) + "\n" for record in records))

    usage = summarize_provider_usage(event_log, "claude")
    assert usage is not None
    assert usage["status"] == "INCONSISTENT" and usage["complete"] is False
    assert usage["sessions_count"] == 2 and usage["records"] == 0
    assert usage["missing_terminal_sessions"] == 1
    assert usage["conflicting_terminal_sessions"] == 1
    assert usage["output_tokens"] == 0


def test_claude_usage_summary_uses_latest_cumulative_result_after_resume(tmp_path):
    event_log = tmp_path / "claude-events.jsonl"
    records = [
        {"event": {"type": "result", "session_id": "session-resumed", "num_turns": 2,
                   "usage": {"input_tokens": 3, "output_tokens": 5}}},
        {"event": {"type": "result", "session_id": "session-resumed", "num_turns": 7,
                   "usage": {"input_tokens": 11, "output_tokens": 17}}},
    ]
    event_log.write_text("".join(json.dumps(record) + "\n" for record in records))

    usage = summarize_provider_usage(event_log, "claude")
    assert usage is not None and usage["complete"] is True
    assert usage["records"] == 1
    assert usage["input_tokens"] == 11 and usage["output_tokens"] == 17


def test_codex_usage_summary_uses_completed_turns(tmp_path):
    event_log = tmp_path / "codex-events.jsonl"
    records = [
        {"event": {"type": "turn.completed", "usage": {
            "input_tokens": 2, "cache_write_input_tokens": 3, "cached_input_tokens": 5,
            "output_tokens": 7, "reasoning_output_tokens": 11,
        }}},
        {"event": {"type": "turn.completed", "usage": {
            "input_tokens": 13, "cache_write_input_tokens": 17, "cached_input_tokens": 19,
            "output_tokens": 23, "reasoning_output_tokens": 29,
        }}},
    ]
    event_log.write_text("".join(json.dumps(record) + "\n" for record in records))

    assert summarize_provider_usage(event_log, "codex") == {
        "provider": "codex", "status": "COMPLETE", "complete": True,
        "sessions_count": 0, "turns_count": 2, "records": 2,
        "missing_terminal_turns": 0, "conflicting_terminal_turns": 0,
        "input_tokens": 15,
        "cache_write_tokens": 20, "cache_read_tokens": 24, "output_tokens": 30,
        "reasoning_output_tokens": 40,
    }


def test_codex_usage_summary_deduplicates_stable_turns_and_reports_conflicts(tmp_path):
    event_log = tmp_path / "codex-events.jsonl"
    base = {
        "provider_session_id": "codex-session-0001",
        "provider_invocation_id": "codex-invocation-0001",
        "provider_turn_index": 1,
    }
    completed = {"type": "turn.completed", "usage": {
        "input_tokens": 2, "cached_input_tokens": 5, "output_tokens": 7,
    }}
    records = [
        {**base, "provider_event_key": "event-0001", "event": {"type": "turn.started"}},
        {**base, "provider_event_key": "event-0002", "event": completed},
        {**base, "provider_event_key": "event-0003", "event": completed},
    ]
    event_log.write_text("".join(json.dumps(record) + "\n" for record in records))

    usage = summarize_provider_usage(event_log, "codex")
    assert usage is not None and usage["status"] == "COMPLETE"
    assert usage["records"] == 1 and usage["output_tokens"] == 7

    records[-1]["event"] = {
        "type": "turn.completed", "usage": {"input_tokens": 2, "output_tokens": 8},
    }
    event_log.write_text("".join(json.dumps(record) + "\n" for record in records))
    usage = summarize_provider_usage(event_log, "codex")
    assert usage is not None and usage["status"] == "INCONSISTENT"
    assert usage["records"] == 0 and usage["conflicting_terminal_turns"] == 1


def test_codex_usage_identity_is_scoped_by_provider_session(tmp_path):
    event_log = tmp_path / "codex-events.jsonl"
    completed = {"type": "turn.completed", "usage": {"output_tokens": 7}}
    records = [
        {
            "provider_session_id": session_id,
            "provider_invocation_id": "codex-invocation-0001",
            "provider_turn_index": 1,
            "provider_event_key": f"event-{index:04d}",
            "event": completed,
        }
        for index, session_id in enumerate(
            ("codex-session-0001", "codex-session-0002"), start=1
        )
    ]
    event_log.write_text("".join(json.dumps(record) + "\n" for record in records))

    usage = summarize_provider_usage(event_log, "codex")
    assert usage is not None and usage["status"] == "COMPLETE"
    assert usage["sessions_count"] == 2 and usage["records"] == 2
    assert usage["output_tokens"] == 14


def test_codex_usage_summary_reports_started_turn_without_completion(tmp_path):
    event_log = tmp_path / "codex-events.jsonl"
    event_log.write_text(json.dumps({
        "provider_session_id": "codex-session-0001",
        "provider_invocation_id": "codex-invocation-0001",
        "provider_turn_index": 1,
        "provider_event_key": "event-0001",
        "event": {"type": "turn.started"},
    }) + "\n")

    usage = summarize_provider_usage(event_log, "codex")
    assert usage is not None and usage["status"] == "INCOMPLETE"
    assert usage["records"] == 0 and usage["missing_terminal_turns"] == 1


def test_runner_starts_persistent_session_and_stops_on_terminal_run(tmp_path, monkeypatch):
    prefix, codex, client = _environment(tmp_path)
    workspace = tmp_path / "workspace"
    calls = []
    states = iter([
        _active_state(),
        {**_active_state(), "stopped": True},
    ])

    def fake_call(_socket, run_id, tool, params):
        calls.append((run_id, tool, params))
        if tool == "inspect_run_state":
            return next(states)
        if tool == "register_provider_session":
            return {"status": "ACTIVE"}
        assert tool == "summary"
        return {"stop_reason": "BUDGET_EXHAUSTED"}

    monkeypatch.setattr("crem_agent.autonomous.rpc_call", fake_call)
    monkeypatch.setattr("crem_agent.autonomous.shutil.which",
                        lambda name: str(client) if name == "crem-agent" else None)
    runner = AutonomousRunner(AutonomousConfig(
        run_id="run-1", socket_path=tmp_path / "agent.sock", model="gpt-test",
        workspace=workspace, analysis_prefix=prefix, codex_executable=codex,
    ))
    runner.event_log.write_text(json.dumps({
        "event": {"type": "turn.completed", "usage": {
            "input_tokens": 2, "cache_write_input_tokens": 3,
            "cached_input_tokens": 5, "output_tokens": 7,
            "reasoning_output_tokens": 11,
        }},
    }) + "\n")
    monkeypatch.setattr(runner, "_preflight_subscription", lambda: None)
    monkeypatch.setattr(runner, "_run_turn", lambda _state, _prompt, callback=None, **_kwargs: (
        (callback and callback("0199aabb-1234-5678-9abc-0123456789ab", None)) or
        0, "0199aabb-1234-5678-9abc-0123456789ab", {"observed_context_tokens": 0, "provider_requests": 1}
    ))

    result = runner.run()

    assert result["status"] == "terminal" and result["turn_count"] == 1
    assert result["provider_usage"] == {
        "provider": "codex", "status": "COMPLETE", "complete": True,
        "sessions_count": 0, "turns_count": 1, "records": 1,
        "missing_terminal_sessions": 0, "conflicting_terminal_sessions": 0,
        "missing_terminal_turns": 0, "conflicting_terminal_turns": 0,
        "listed_cost_usd": 0.0, "input_tokens": 2,
        "cache_write_tokens": 3, "cache_read_tokens": 5,
        "output_tokens": 7, "reasoning_output_tokens": 11,
    }
    state = json.loads((workspace / "orchestrator.json").read_text())
    assert state["session_id"] == result["session_id"]
    assert state["model"] == "gpt-test" and "terminal_at" in state
    assert (workspace / "AGENT_CONTRACT.md").is_file()
    manifest = json.loads((workspace / "tool-manifest.json").read_text())
    assert "apply_crem_operation" in manifest["tools"]
    assert calls[-1][1] == "summary"


def test_already_terminal_run_uses_authoritative_usage_without_disposable_history(
    tmp_path, monkeypatch,
):
    prefix, codex, client = _environment(tmp_path)
    expected_usage = {
        "provider": "codex", "records": 9, "input_tokens": 101,
        "cache_write_tokens": 102, "cache_read_tokens": 103,
        "output_tokens": 104, "reasoning_output_tokens": 105,
    }
    calls = []

    def fake_call(_socket, _run_id, tool, _params, **kwargs):
        calls.append((tool, kwargs))
        if tool == "inspect_run_state":
            return {**_active_state(), "stopped": True}
        if tool == "summary":
            return {"stop_reason": "BUDGET_EXHAUSTED"}
        assert tool == "get_provider_usage"
        return expected_usage

    monkeypatch.setenv("CREM_AGENT_MANAGEMENT_TOKEN", "m" * 43)
    monkeypatch.setattr("crem_agent.autonomous.rpc_call", fake_call)
    monkeypatch.setattr(
        "crem_agent.autonomous.shutil.which",
        lambda name: str(client) if name == "crem-agent" else None,
    )
    runner = AutonomousRunner(AutonomousConfig(
        run_id="run-1", socket_path=tmp_path / "agent.sock", model="gpt-test",
        workspace=tmp_path / "new-disposable-workspace", analysis_prefix=prefix,
        codex_executable=codex,
    ))
    monkeypatch.setattr(runner, "_preflight_subscription", lambda: None)

    result = runner.run()

    assert result["status"] == "already_terminal"
    assert result["provider_usage"] == expected_usage
    assert calls[-1] == ("get_provider_usage", {"management_token": "m" * 43})


def test_codex_json_events_stream_safely_and_report_session_immediately(tmp_path, monkeypatch, capsys):
    prefix, codex, client = _environment(tmp_path)
    monkeypatch.setattr("crem_agent.autonomous.shutil.which",
                        lambda name: str(client) if name == "crem-agent" else None)
    session_id = "0199aabb-1234-5678-9abc-0123456789ab"
    session_token = "session-capability-value-that-must-be-redacted"

    class Input(io.StringIO):
        def close(self):
            self.saved = self.getvalue()

    class Process:
        def __init__(self):
            self.stdin = Input()
            self.stdout = io.StringIO("".join([
                json.dumps({"type": "thread.started", "thread_id": session_id}) + "\n",
                json.dumps({
                    "type": "item.completed",
                    "message": f"sk-abcdefghijklmnopqrstuvwxyz {session_token}",
                }) + "\n",
            ]))

        def wait(self, timeout=None):
            return 0

        def terminate(self):
            pass

        def kill(self):
            pass

    process = Process()
    monkeypatch.setattr("crem_agent.autonomous.subprocess.Popen", lambda *_args, **_kwargs: process)
    runner = AutonomousRunner(AutonomousConfig(
        run_id="run-1", model="gpt-test", workspace=tmp_path / "workspace",
        analysis_prefix=prefix, codex_executable=codex,
    ))
    archived = []
    monkeypatch.setattr(
        runner, "_archive_provider_event",
        lambda archived_session, event, recorded_at, **metadata: archived.append(
            (archived_session, event, recorded_at, metadata)
        ),
    )
    observed = []
    exit_code, discovered, _telemetry = runner._run_turn(
        {"session_id": None, "model": "gpt-test"}, "contract",
        lambda session, token: observed.append((session, token)),
        session_token=session_token,
    )
    assert exit_code == 0 and discovered == session_id
    assert observed == [(session_id, session_token)]
    assert process.stdin.saved == "contract"
    output = capsys.readouterr().out
    assert "sk-" not in output and session_token not in output and "REDACTED" in output
    log = (runner.workspace / "codex-events.jsonl").read_text()
    assert "sk-" not in log and session_token not in log and session_id in log
    assert [item[0] for item in archived] == [session_id, session_id]
    archive_json = json.dumps([item[1] for item in archived])
    assert "sk-" not in archive_json and session_token not in archive_json
    assert len({item[3]["event_key"] for item in archived}) == 2
    assert len({item[3]["provider_invocation_id"] for item in archived}) == 1


def test_provider_interruption_terminates_its_process_group(tmp_path, monkeypatch):
    prefix, codex, client = _environment(tmp_path)
    monkeypatch.setattr("crem_agent.autonomous.shutil.which",
                        lambda name: str(client) if name == "crem-agent" else None)
    options = {}
    signals = []

    class Process:
        pid = 123456
        stdin = io.StringIO()
        stdout = io.StringIO('{"type":"thread.started","thread_id":"session-12345678"}\n')

        def wait(self, timeout=None):
            return 0

    def launch(*_args, **kwargs):
        options.update(kwargs)
        return Process()

    monkeypatch.setattr("crem_agent.autonomous.subprocess.Popen", launch)
    monkeypatch.setattr("crem_agent.autonomous.os.killpg",
                        lambda pid, sig: signals.append((pid, sig)))
    runner = AutonomousRunner(AutonomousConfig(
        run_id="run-1", model="gpt-test", workspace=tmp_path / "workspace",
        analysis_prefix=prefix, codex_executable=codex,
    ))

    with pytest.raises(RuntimeError, match="interrupted"):
        runner._run_turn(
            {"session_id": None, "model": "gpt-test"}, "contract",
            session_callback=lambda *_args: (_ for _ in ()).throw(RuntimeError("interrupted")),
        )
    assert options["start_new_session"] is True
    assert signals == [(123456, signal.SIGTERM), (123456, signal.SIGKILL)]


def test_oversized_provider_event_is_rejected_and_child_group_stopped(tmp_path, monkeypatch):
    prefix, codex, client = _environment(tmp_path)
    monkeypatch.setattr("crem_agent.autonomous.shutil.which",
                        lambda name: str(client) if name == "crem-agent" else None)
    monkeypatch.setattr("crem_agent.autonomous._MAX_PROVIDER_EVENT_CHARS", 32)
    signals = []

    class Process:
        pid = 123456
        stdin = io.StringIO()
        stdout = io.StringIO("x" * 100 + "\n")

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr("crem_agent.autonomous.subprocess.Popen",
                        lambda *_args, **_kwargs: Process())
    monkeypatch.setattr("crem_agent.autonomous.os.killpg",
                        lambda pid, sig: signals.append((pid, sig)))
    runner = AutonomousRunner(AutonomousConfig(
        run_id="run-1", model="gpt-test", workspace=tmp_path / "workspace",
        analysis_prefix=prefix, codex_executable=codex,
    ))

    with pytest.raises(StateError, match="oversized event"):
        runner._run_turn({"session_id": None, "model": "gpt-test"}, "contract")
    assert signals == [(123456, signal.SIGTERM), (123456, signal.SIGKILL)]


@pytest.mark.parametrize("phase_tracked", [False, True])
def test_runner_reuses_session_and_fails_resumably_after_no_progress(tmp_path, monkeypatch, phase_tracked):
    prefix, codex, client = _environment(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    session_id = "0199aabb-1234-5678-9abc-0123456789ab"
    (workspace / "orchestrator.json").write_text(json.dumps({
        "run_id": "run-1", "model": "gpt-test", "session_id": session_id,
        "turn_count": 1, "created_at": "now",
    }))
    initial = _active_state()
    if phase_tracked:
        initial["search_strategy"] = {"mode": "auto", "transformation_potential": False}
        initial["search_phase"] = {"active_phase": "EXPLORATION"}
    monkeypatch.setattr("crem_agent.autonomous.rpc_call", lambda *_args, **_kwargs: initial)
    monkeypatch.setattr("crem_agent.autonomous.shutil.which",
                        lambda name: str(client) if name == "crem-agent" else None)
    runner = AutonomousRunner(AutonomousConfig(
        run_id="run-1", model="gpt-test", workspace=workspace,
        analysis_prefix=prefix, codex_executable=codex, max_stalled_turns=1,
    ))
    monkeypatch.setattr(runner, "_preflight_subscription", lambda: None)
    prompts = []

    def run_turn(_state, prompt, _callback=None, **_kwargs):
        prompts.append(prompt)
        return 0, None, {"observed_context_tokens": 0, "provider_requests": 1}

    monkeypatch.setattr(runner, "_run_turn", run_turn)

    assert "resume" in runner._command(json.loads((workspace / "orchestrator.json").read_text()))
    with pytest.raises(StateError, match="without changing authoritative run state"):
        runner.run()
    baseline = _render_template(_load_template("resume_prompt"), {})
    if phase_tracked:
        assert prompts[0].startswith(baseline)
        assert "Continue the recorded phase" in prompts[0]
        assert "phase_decision" in prompts[0]
    else:
        assert prompts == [baseline]
    assert json.loads((workspace / "orchestrator.json").read_text())["turn_count"] == 2


def test_runner_never_resumes_authoritatively_retired_session(tmp_path, monkeypatch):
    prefix, codex, client = _environment(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    retired = "0199aabb-1234-5678-9abc-0123456789ab"
    replacement = "0299aabb-1234-5678-9abc-0123456789ab"
    (workspace / "orchestrator.json").write_text(json.dumps({
        "run_id": "run-1", "agent": "codex", "model": "gpt-test",
        "session_id": retired, "turn_count": 1, "created_at": "now",
    }))
    states = iter([
        {**_active_state(), "active_provider_session": None,
         "current_session_rollover": {
             "completed_iteration": 1, "retired_session_id": retired,
             "handoff_sha256": "a" * 64,
         },
         "current_handoff": {
             "available": True, "completed_iteration": 1,
             "handoff_sha256": "a" * 64,
         }},
        {**_active_state(), "stopped": True},
    ])
    calls = []

    def fake_call(_socket, _run_id, tool, params):
        calls.append((tool, params))
        if tool == "inspect_run_state":
            return next(states)
        if tool == "register_provider_session":
            return {"status": "ACTIVE"}
        assert tool == "summary"
        return {"stop_reason": "ERROR"}

    monkeypatch.setattr("crem_agent.autonomous.rpc_call", fake_call)
    monkeypatch.setattr("crem_agent.autonomous.shutil.which",
                        lambda name: str(client) if name == "crem-agent" else None)
    runner = AutonomousRunner(AutonomousConfig(
        run_id="run-1", model="gpt-test", workspace=workspace,
        analysis_prefix=prefix, codex_executable=codex,
    ))
    monkeypatch.setattr(runner, "_preflight_subscription", lambda: None)
    prompts = []

    def run_turn(state, prompt, callback=None, **_kwargs):
        assert state["session_id"] is None
        prompts.append(prompt)
        if callback:
            callback(replacement, None)
        return 0, replacement, {"observed_context_tokens": 0, "provider_requests": 1}

    monkeypatch.setattr(runner, "_run_turn", run_turn)

    result = runner.run()

    assert result["session_id"] == replacement
    assert prompts == [_render_template(_load_template("rollover_prompt"), {
        "CALL_PREFIX": runner._call_prefix(),
        "MANIFEST_PATH": str(workspace / "tool-manifest.json"),
    })]
    assert "{{" not in prompts[0]
    assert "Read AGENT_CONTRACT.md." not in prompts[0]
    assert ("register_provider_session", {
        "session_id": replacement, "provider": "codex", "model": "gpt-test",
    }) in calls


def test_rollover_removes_direct_transcript_and_preserves_usage_totals(tmp_path, monkeypatch):
    prefix, codex, client = _environment(tmp_path)
    monkeypatch.setattr("crem_agent.autonomous.shutil.which",
                        lambda name: str(client) if name == "crem-agent" else None)
    runner = AutonomousRunner(AutonomousConfig(
        run_id="run-1", model="gpt-test", workspace=tmp_path / "workspace",
        analysis_prefix=prefix, codex_executable=codex,
    ))
    runner.event_log.write_text(json.dumps({"event": {
        "type": "turn.completed", "usage": {
            "input_tokens": 2, "cached_input_tokens": 3, "output_tokens": 5,
        },
    }}) + "\n")
    state = {"session_id": "session-retired-0001"}
    changed = runner._synchronize_provider_session(state, {
        "active_provider_session": None,
        "current_session_rollover": {"retired_session_id": "session-retired-0001"},
    }, "gpt-test")

    assert changed is True and not runner.event_log.exists()
    assert state["retired_provider_usage"]["input_tokens"] == 2
    assert state["retired_provider_usage"]["cache_read_tokens"] == 3
    assert state["retired_provider_usage"]["output_tokens"] == 5


def test_runner_requires_model_recorded_at_initialization(tmp_path, monkeypatch):
    prefix, codex, client = _environment(tmp_path)
    monkeypatch.setattr("crem_agent.autonomous.rpc_call",
                        lambda *_args, **_kwargs: {**_active_state(None), "agent_model": None})
    monkeypatch.setattr("crem_agent.autonomous.shutil.which",
                        lambda name: str(client) if name == "crem-agent" else None)
    runner = AutonomousRunner(AutonomousConfig(
        run_id="run-1", model="gpt-test", workspace=tmp_path / "workspace",
        analysis_prefix=prefix, codex_executable=codex,
    ))
    monkeypatch.setattr(runner, "_preflight_subscription", lambda: None)
    with pytest.raises(ConfigurationError, match="no agent_model"):
        runner.run()


def test_subscription_preflight_rejects_non_chatgpt_auth(tmp_path, monkeypatch):
    prefix, codex, client = _environment(tmp_path)
    monkeypatch.setattr("crem_agent.autonomous.shutil.which",
                        lambda name: str(client) if name == "crem-agent" else None)
    monkeypatch.setattr("crem_agent.autonomous.subprocess.run", lambda *_args, **_kwargs:
                        SimpleNamespace(returncode=0, stdout="Logged in using another method"))
    runner = AutonomousRunner(AutonomousConfig(
        run_id="run-1", model="gpt-test", workspace=tmp_path / "workspace",
        analysis_prefix=prefix, codex_executable=codex,
    ))
    with pytest.raises(ConfigurationError, match="ChatGPT subscription"):
        runner._preflight_subscription()


def test_claude_subscription_preflight_requires_claude_ai_subscription(tmp_path, monkeypatch):
    prefix, claude, client = _environment(tmp_path)
    monkeypatch.setattr("crem_agent.autonomous.shutil.which",
                        lambda name: str(client) if name == "crem-agent" else None)
    status = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty",
              "subscriptionType": "team"}
    monkeypatch.setattr("crem_agent.autonomous.subprocess.run", lambda *_args, **_kwargs:
                        SimpleNamespace(returncode=0, stdout=json.dumps(status)))
    runner = AutonomousRunner(AutonomousConfig(
        run_id="run-1", agent="claude", model="sonnet", workspace=tmp_path / "workspace",
        analysis_prefix=prefix, claude_executable=claude,
    ))
    runner._preflight_subscription()

    for rejected in (
        {**status, "authMethod": "apiKey"},
        {**status, "apiProvider": "bedrock"},
        {**status, "subscriptionType": None},
    ):
        monkeypatch.setattr("crem_agent.autonomous.subprocess.run", lambda *_args, value=rejected,
                            **_kwargs: SimpleNamespace(returncode=0, stdout=json.dumps(value)))
        with pytest.raises(ConfigurationError, match="Claude.ai subscription"):
            runner._preflight_subscription()


def test_claude_command_is_noninteractive_pinned_and_resumable(tmp_path, monkeypatch):
    prefix, claude, client = _environment(tmp_path)
    monkeypatch.setattr("crem_agent.autonomous.shutil.which",
                        lambda name: str(client) if name == "crem-agent" else None)
    runner = AutonomousRunner(AutonomousConfig(
        run_id="run-1", agent="claude", model="sonnet", effort="low", workspace=tmp_path / "workspace",
        analysis_prefix=prefix, claude_executable=claude,
    ))
    initial = runner._command({"model": "sonnet", "effort": "low", "session_id": None})
    assert initial[0] == str(claude.resolve())
    assert "--print" in initial and "stream-json" in initial and "--safe-mode" in initial
    assert initial[initial.index("--model") + 1] == "sonnet"
    assert initial[initial.index("--effort") + 1] == "low"
    assert "--resume" not in initial

    session_id = "0199aabb-1234-5678-9abc-0123456789ab"
    resumed = runner._command({"model": "sonnet", "effort": "low", "session_id": session_id})
    assert resumed[resumed.index("--resume") + 1] == session_id
    assert resumed[resumed.index("--effort") + 1] == "low"


def test_autonomous_config_rejects_provider_unsupported_effort(tmp_path):
    prefix, _codex, _client = _environment(tmp_path)
    with pytest.raises(ConfigurationError, match="effort for codex"):
        AutonomousConfig(run_id="run-1", agent="codex", effort="max", analysis_prefix=prefix).validate()


def test_resumed_session_preserves_effort_and_rejects_changes(tmp_path):
    state_path = tmp_path / "orchestrator.json"
    state_path.write_text(json.dumps({
        "run_id": "run-1", "agent": "claude", "model": "sonnet", "effort": "low",
        "session_id": None,
    }))
    inherited = _load_state(state_path, AutonomousConfig(run_id="run-1", agent="claude"))
    assert inherited["effort"] == "low"
    with pytest.raises(ConfigurationError, match="requested effort differs"):
        _load_state(state_path, AutonomousConfig(run_id="run-1", agent="claude", effort="high"))


def test_runner_rejects_agent_provider_mismatch(tmp_path, monkeypatch):
    prefix, claude, client = _environment(tmp_path)
    monkeypatch.setattr("crem_agent.autonomous.rpc_call", lambda *_args, **_kwargs:
                        {**_active_state("sonnet"), "agent_provider": "codex"})
    monkeypatch.setattr("crem_agent.autonomous.shutil.which",
                        lambda name: str(client) if name == "crem-agent" else None)
    runner = AutonomousRunner(AutonomousConfig(
        run_id="run-1", agent="claude", model="sonnet", workspace=tmp_path / "workspace",
        analysis_prefix=prefix, claude_executable=claude,
    ))
    monkeypatch.setattr(runner, "_preflight_subscription", lambda: None)
    with pytest.raises(ConfigurationError, match="immutable run provider"):
        runner.run()


def test_local_autonomous_mode_uses_typed_direct_cli_and_service(tmp_path, monkeypatch):
    prefix, codex, client = _environment(tmp_path)
    database = tmp_path / "run.db"
    database.write_bytes(b"sqlite fixture")
    monkeypatch.setattr("crem_agent.autonomous.shutil.which",
                        lambda name: str(client) if name == "crem-agent" else None)
    service = object()
    monkeypatch.setattr("crem_agent.autonomous.AgentService.resume",
                        lambda path: service if path == database.resolve() else None)
    calls = []
    monkeypatch.setattr("crem_agent.autonomous.dispatch_tool",
                        lambda actual, tool, params: calls.append((actual, tool, params)) or {"ok": True})
    runner = AutonomousRunner(AutonomousConfig(
        run_id=local_run_id(database), agent="codex", model="gpt-test", effort="low",
        workspace=tmp_path / "workspace", analysis_prefix=prefix,
        codex_executable=codex, db_path=database, local_dev=True,
    ))

    assert runner._tool_call("inspect_run_state", {}) == {"ok": True}
    assert calls == [(service, "inspect_run_state", {})]
    prefix_text = runner._call_prefix()
    assert "--db" in prefix_text and str(database.resolve()) in prefix_text
    assert "--local-dev" in prefix_text and "--run" not in prefix_text
    contract = _flat(runner._write_contract())
    assert "Advisory same-user execution boundary" in contract
    assert "operating system does not enforce" in contract
    # --local-dev dispatches into the library, so RPC-boundary tools must not be offered.
    manifest = json.loads((runner.workspace / "tool-manifest.json").read_text())
    assert "export_readonly_snapshot" not in manifest["tools"]
    assert "import_artifact" not in manifest["tools"]
    assert "exported disposable snapshots" not in contract
    command = runner._command({"model": "gpt-test", "effort": "low", "session_id": None})
    assert "--approve-for-me" in command
    assert "--sandbox" not in command
    configs = [command[index + 1] for index, value in enumerate(command) if value == "--config"]
    assert 'model_reasoning_effort="low"' in configs
    allowed = [command[index + 1] for index, value in enumerate(command) if value == "--add-dir"]
    assert str(database.parent) in allowed
    resumed = runner._command({"model": "gpt-test", "effort": "low",
                               "session_id": "0199aabb-1234-5678-9abc-0123456789ab"})
    assert "--add-dir" not in resumed and "--approve-for-me" not in resumed
    configs = [resumed[index + 1] for index, value in enumerate(resumed) if value == "--config"]
    assert 'sandbox_mode="workspace-write"' in configs
    assert 'approval_policy="never"' in configs
    assert 'model_reasoning_effort="low"' in configs
    roots = next(value for value in configs if value.startswith("sandbox_workspace_write.writable_roots="))
    assert str(database.parent) in roots and str(prefix) in roots


def test_run_cli_builds_autonomous_configuration(tmp_path, monkeypatch, capsys):
    prefix, _codex, _client = _environment(tmp_path)
    captured = {}

    def fake(config):
        captured["config"] = config
        return {"status": "terminal"}

    monkeypatch.setattr("crem_agent.cli._run_autonomous", fake)
    assert cli_main([
        "run", "--run", "run-1", "--agent", "claude", "--model", "sonnet", "--effort", "low",
        "--analysis-prefix", str(prefix), "--workspace", str(tmp_path / "work"),
    ]) == 0
    assert captured["config"].run_id == "run-1"
    assert captured["config"].agent == "claude"
    assert captured["config"].model == "sonnet"
    assert captured["config"].effort == "low"
    assert json.loads(capsys.readouterr().out)["result"]["status"] == "terminal"


def test_run_cli_builds_local_autonomous_configuration(tmp_path, monkeypatch, capsys):
    prefix, _codex, _client = _environment(tmp_path)
    database = tmp_path / "run.db"
    database.write_bytes(b"db")
    captured = {}

    def fake(config):
        captured["config"] = config
        return {"status": "terminal"}

    monkeypatch.setattr("crem_agent.cli._run_autonomous", fake)

    assert cli_main([
        "run", "--db", str(database), "--local-dev", "--agent", "codex",
        "--model", "gpt-test", "--analysis-prefix", str(prefix),
    ]) == 0
    config = captured["config"]
    assert config.db_path == database and config.local_dev is True
    assert config.run_id == local_run_id(database)


def test_run_cli_requires_explicit_local_dev_acknowledgement(tmp_path, capsys):
    assert cli_main(["run", "--db", str(tmp_path / "run.db")]) == 2
    error = json.loads(capsys.readouterr().out)
    assert error["error"] == "InvalidArguments"
    assert "--local-dev" in error["message"]


@pytest.mark.parametrize("name", ["protein_h.pdb", "active_site.pdb"])
def test_mounted_analysis_input_without_advertised_path_fails_closed(
    tmp_path, monkeypatch, name,
):
    """A readable scientific input must never be silently omitted from the contract."""
    prefix, codex, client = _environment(tmp_path)
    monkeypatch.setenv("CREM_AGENT_FILESYSTEM_ISOLATED", "1")
    monkeypatch.delenv("CREM_AGENT_PROTEIN_H_PATH", raising=False)
    monkeypatch.delenv("CREM_AGENT_ACTIVE_SITE_PATH", raising=False)
    root = _mount_analysis_inputs(tmp_path, monkeypatch)
    (Path(root) / name).write_text("ATOM\n")
    monkeypatch.setattr("crem_agent.autonomous.shutil.which",
                        lambda item: str(client) if item == "crem-agent" else None)
    runner = AutonomousRunner(AutonomousConfig(
        run_id="run-1", socket_path=Path("/workspace/service/agent.sock"),
        model="gpt-test", workspace=tmp_path / "workspace",
        analysis_prefix=prefix, codex_executable=codex,
    ))
    with pytest.raises(ConfigurationError, match="refusing to hide it"):
        runner._write_contract()


def test_advertised_analysis_input_that_is_unreadable_fails_closed(tmp_path, monkeypatch):
    prefix, codex, client = _environment(tmp_path)
    monkeypatch.setenv("CREM_AGENT_FILESYSTEM_ISOLATED", "1")
    root = _mount_analysis_inputs(tmp_path, monkeypatch)
    monkeypatch.setenv("CREM_AGENT_PROTEIN_H_PATH", f"{root}/protein_h.pdb")
    monkeypatch.delenv("CREM_AGENT_ACTIVE_SITE_PATH", raising=False)
    monkeypatch.setattr("crem_agent.autonomous.shutil.which",
                        lambda item: str(client) if item == "crem-agent" else None)
    runner = AutonomousRunner(AutonomousConfig(
        run_id="run-1", socket_path=Path("/workspace/service/agent.sock"),
        model="gpt-test", workspace=tmp_path / "workspace",
        analysis_prefix=prefix, codex_executable=codex,
    ))
    with pytest.raises(ConfigurationError, match="cannot read that file"):
        runner._write_contract()


def test_analysis_input_outside_the_sandbox_mount_fails_closed(tmp_path, monkeypatch):
    """A drifted mount policy must raise rather than advertise an unmappable path."""
    prefix, codex, client = _environment(tmp_path)
    monkeypatch.setenv("CREM_AGENT_FILESYSTEM_ISOLATED", "1")
    root = _mount_analysis_inputs(tmp_path, monkeypatch, "protein_h.pdb")
    monkeypatch.setenv("CREM_AGENT_PROTEIN_H_PATH", "/elsewhere/protein_h.pdb")
    monkeypatch.delenv("CREM_AGENT_ACTIVE_SITE_PATH", raising=False)
    monkeypatch.setattr("crem_agent.autonomous.shutil.which",
                        lambda item: str(client) if item == "crem-agent" else None)
    runner = AutonomousRunner(AutonomousConfig(
        run_id="run-1", socket_path=Path("/workspace/service/agent.sock"),
        model="gpt-test", workspace=tmp_path / "workspace",
        analysis_prefix=prefix, codex_executable=codex,
    ))
    with pytest.raises(ConfigurationError, match="unmappable scientific input"):
        runner._write_contract()
    assert root  # the mount itself was well-formed; only the advertised path drifted


def test_run_without_analysis_inputs_advertises_none(tmp_path, monkeypatch):
    prefix, codex, client = _environment(tmp_path)
    monkeypatch.setenv("CREM_AGENT_FILESYSTEM_ISOLATED", "1")
    monkeypatch.delenv("CREM_AGENT_PROTEIN_H_PATH", raising=False)
    monkeypatch.delenv("CREM_AGENT_ACTIVE_SITE_PATH", raising=False)
    _mount_analysis_inputs(tmp_path, monkeypatch)
    monkeypatch.setattr("crem_agent.autonomous.shutil.which",
                        lambda item: str(client) if item == "crem-agent" else None)
    runner = AutonomousRunner(AutonomousConfig(
        run_id="run-1", socket_path=Path("/workspace/service/agent.sock"),
        model="gpt-test", workspace=tmp_path / "workspace",
        analysis_prefix=prefix, codex_executable=codex,
    ))
    contract = runner._write_contract()
    assert "protein_h.pdb" not in contract and "active_site.pdb" not in contract
    assert "/workspace/run.sqlite3" in contract


def test_manifest_stop_run_note_agrees_with_the_contract_and_service(tmp_path, monkeypatch):
    """The manifest note is a third source of truth; it must not contradict the others."""
    prefix, codex, client = _environment(tmp_path)
    monkeypatch.setattr("crem_agent.autonomous.shutil.which",
                        lambda item: str(client) if item == "crem-agent" else None)
    runner = AutonomousRunner(AutonomousConfig(
        run_id="run-1", model="gpt-test", workspace=tmp_path / "workspace",
        analysis_prefix=prefix, codex_executable=codex,
    ))
    contract = _flat(runner._write_contract())
    note = json.loads(
        (runner.workspace / "tool-manifest.json").read_text()
    )["tools"]["stop_run"]["notes"]

    # The ERROR exception the contract and stop_run() both implement.
    assert "unless an unrecoverable failure" in note
    assert "use ERROR and keep its" in note
    assert "NO_VALID_ACTIONS is rejected at remaining=0" in note
    assert "budget exhaustion is recorded separately as run state" in note
    # The note must not restate the superseded absolute rule.
    assert "reason must be BUDGET_EXHAUSTED;" not in note
    assert "The single exception is an unrecoverable failure" in contract


def test_manifest_hides_the_finish_iteration_alias(tmp_path, monkeypatch):
    """One advertised name per action: record_agent_state stays a silent alias."""
    prefix, codex, client = _environment(tmp_path)
    monkeypatch.setattr("crem_agent.autonomous.shutil.which",
                        lambda item: str(client) if item == "crem-agent" else None)
    runner = AutonomousRunner(AutonomousConfig(
        run_id="run-1", model="gpt-test", workspace=tmp_path / "workspace",
        analysis_prefix=prefix, codex_executable=codex,
    ))
    runner._write_contract()
    manifest = json.loads((runner.workspace / "tool-manifest.json").read_text())
    assert "record_agent_state" not in manifest["tools"]
    assert "finish_iteration" in manifest["tools"]
    # The service still accepts the alias for compatibility.
    assert "record_agent_state" in ALLOWED_TOOLS


# --- built-in Claude tool-surface trimming (#3) ---------------------------

def test_claude_command_defaults_to_a_trimmed_tool_surface(tmp_path, monkeypatch):
    prefix, claude, client = _environment(tmp_path)
    monkeypatch.setattr("crem_agent.autonomous.shutil.which",
                        lambda name: str(client) if name == "crem-agent" else None)
    runner = AutonomousRunner(AutonomousConfig(
        run_id="run-1", agent="claude", model="sonnet", workspace=tmp_path / "workspace",
        analysis_prefix=prefix, claude_executable=claude,
    ))
    command = runner._command({"model": "sonnet", "session_id": None})
    assert command[command.index("--tools") + 1] == "Bash,Read,Write"
    assert "--disable-slash-commands" in command


def test_claude_tools_default_value_restores_the_full_built_in_set(tmp_path, monkeypatch):
    prefix, claude, client = _environment(tmp_path)
    monkeypatch.setattr("crem_agent.autonomous.shutil.which",
                        lambda name: str(client) if name == "crem-agent" else None)
    runner = AutonomousRunner(AutonomousConfig(
        run_id="run-1", agent="claude", model="sonnet", workspace=tmp_path / "workspace",
        analysis_prefix=prefix, claude_executable=claude, claude_tools="default",
    ))
    command = runner._command({"model": "sonnet", "session_id": None})
    assert "--tools" not in command
    # --disable-slash-commands is unconditional: it only removes Skill/plugin
    # orchestration, which this contract never asks the agent to use.
    assert "--disable-slash-commands" in command


def test_codex_command_is_unaffected_by_claude_tools(tmp_path, monkeypatch):
    prefix, codex, client = _environment(tmp_path)
    monkeypatch.setattr("crem_agent.autonomous.shutil.which",
                        lambda name: str(client) if name == "crem-agent" else None)
    runner = AutonomousRunner(AutonomousConfig(
        run_id="run-1", agent="codex", model="gpt-test", workspace=tmp_path / "workspace",
        analysis_prefix=prefix, codex_executable=codex,
    ))
    command = runner._command({"model": "gpt-test", "session_id": None})
    assert "--tools" not in command
    assert "--disable-slash-commands" not in command


@pytest.mark.parametrize("value,match", [
    ("", "comma-separated list of tool names"),
    ("Read,Write", "must include Bash"),
    ("Bash, Read", "comma-separated list of tool names"),
    ("Bash,Read!", "comma-separated list of tool names"),
])
def test_claude_tools_validation_rejects_unusable_or_malformed_values(tmp_path, value, match):
    prefix, _codex, _client = _environment(tmp_path)
    with pytest.raises(ConfigurationError, match=match):
        AutonomousConfig(run_id="run-1", agent="claude", claude_tools=value,
                         analysis_prefix=prefix).validate()


def test_claude_tools_default_sentinel_and_valid_lists_pass_validation(tmp_path):
    prefix, _codex, _client = _environment(tmp_path)
    AutonomousConfig(run_id="run-1", agent="claude", claude_tools="default",
                     analysis_prefix=prefix).validate()
    AutonomousConfig(run_id="run-1", agent="claude", claude_tools="Bash,Read,Write,Edit",
                     analysis_prefix=prefix).validate()


def test_claude_tools_is_pinned_across_resumes_like_effort(tmp_path):
    """The built-in tool surface must stay fixed for one session, like the model."""
    state_path = tmp_path / "orchestrator.json"
    state_path.write_text(json.dumps({
        "run_id": "run-1", "agent": "claude", "model": "sonnet", "effort": None,
        "claude_tools": "Bash,Read,Write", "session_id": None,
    }))
    inherited = _load_state(state_path, AutonomousConfig(run_id="run-1", agent="claude"))
    assert inherited["claude_tools"] == "Bash,Read,Write"
    with pytest.raises(ConfigurationError, match="requested claude_tools differs"):
        _load_state(state_path, AutonomousConfig(
            run_id="run-1", agent="claude", claude_tools="Bash,Read,Write,Edit"))
    # Requesting the exact persisted value is always an idempotent no-op.
    _load_state(state_path, AutonomousConfig(
        run_id="run-1", agent="claude", claude_tools="Bash,Read,Write"))


def test_fresh_state_adopts_the_requested_claude_tools(tmp_path):
    state_path = tmp_path / "orchestrator.json"
    value = _load_state(state_path, AutonomousConfig(
        run_id="run-1", agent="claude", claude_tools="Bash,Read"))
    assert value["claude_tools"] == "Bash,Read"


def test_claude_tools_cli_flag_reaches_isolated_run_config(tmp_path, monkeypatch):
    """--claude-tools must thread from the CLI through to the sandboxed child argv."""
    import crem_agent.cli as cli_module

    captured = {}

    def fake_run_isolated(config):
        captured["config"] = config
        return {"status": "terminal"}

    monkeypatch.setattr(cli_module, "_run_isolated", fake_run_isolated)
    crem_db = tmp_path / "v2.db"; crem_db.touch()
    exit_code = cli_main([
        "isolated-run", "--run", "run-1", "--workspace-root", str(tmp_path / "ws"),
        "--state-root", str(tmp_path / "state"), "--crem-db", str(crem_db),
        "--backend", "qvina", "--agent", "claude", "--model", "sonnet",
        "--claude-tools", "Bash,Read",
    ])
    assert exit_code == 0
    assert captured["config"].claude_tools == "Bash,Read"


def test_codex_state_is_not_gated_by_the_claude_only_tool_surface(tmp_path):
    """A Claude-only knob must never block a Codex resume."""
    state_path = tmp_path / "orchestrator.json"
    state_path.write_text(json.dumps({
        "run_id": "run-1", "agent": "codex", "model": "gpt-test", "effort": None,
        "claude_tools": "Bash,Read,Write", "session_id": None,
    }))
    # Changing it under Codex is irrelevant, so it must not raise.
    _load_state(state_path, AutonomousConfig(
        run_id="run-1", agent="codex", claude_tools="default"))
    # Fresh Codex state does not carry the field at all.
    fresh = _load_state(tmp_path / "absent.json", AutonomousConfig(run_id="run-1", agent="codex"))
    assert "claude_tools" not in fresh


def test_codex_validation_ignores_the_claude_only_tool_surface(tmp_path):
    prefix, _codex, _client = _environment(tmp_path)
    AutonomousConfig(
        run_id="run-1", agent="codex", claude_tools="not a Claude tool list",
        analysis_prefix=prefix,
    ).validate()


def test_legacy_active_claude_session_cannot_silently_adopt_trimmed_tools(tmp_path):
    state_path = tmp_path / "orchestrator.json"
    state_path.write_text(json.dumps({
        "run_id": "run-1", "agent": "claude", "model": "sonnet", "effort": None,
        "session_id": "0199aabb-1234-5678-9abc-0123456789ab",
    }))
    with pytest.raises(ConfigurationError, match="requested claude_tools differs"):
        _load_state(state_path, AutonomousConfig(run_id="run-1", agent="claude"))
    resumed = _load_state(state_path, AutonomousConfig(
        run_id="run-1", agent="claude", claude_tools="default"))
    assert resumed["claude_tools"] == "default"


def test_authoritative_claude_tool_surface_is_checked_before_session_recovery(
    tmp_path, monkeypatch,
):
    prefix, claude, client = _environment(tmp_path)
    monkeypatch.setattr(
        "crem_agent.autonomous.shutil.which",
        lambda name: str(client) if name == "crem-agent" else None,
    )
    runner = AutonomousRunner(AutonomousConfig(
        run_id="run-1", agent="claude", model="sonnet",
        workspace=tmp_path / "workspace", analysis_prefix=prefix,
        claude_executable=claude, claude_tools="Bash,Read,Write",
    ))
    session_id = "0199aabb-1234-5678-9abc-0123456789ab"
    state = {"session_id": None}

    with pytest.raises(ConfigurationError, match="authoritative provider session"):
        runner._synchronize_provider_session(state, {
            "active_provider_session": {
                "session_id": session_id, "tool_surface": "default",
            },
        }, "sonnet")

    assert runner._synchronize_provider_session(state, {
        "active_provider_session": {
            "session_id": session_id, "tool_surface": "Bash,Read,Write",
        },
    }, "sonnet") is True
    assert state["session_id"] == session_id
    assert state["claude_tools"] == "Bash,Read,Write"


def test_contract_does_not_promise_automatic_background_reinvocation(tmp_path):
    """Waiting must use supported provider mechanisms, not an assumed runner trigger."""
    contract = _flat(_contract("run-1", "crem-agent call --run run-1", tmp_path))
    assert "supported wait/continuation mechanism" in contract
    assert "save large outputs to workspace files" in contract
    assert "avoid busy polling" in contract
    assert "re-invoked automatically when it exits" not in contract


def test_contract_guides_informative_experiments_without_forcing_batch_or_operation(tmp_path):
    contract = _flat(_contract("run-1", "crem-agent call --run run-1", tmp_path))
    for guidance in (
        "Radius controls chemical-environment matching, not fragment size or spatial reach",
        "`min_inc`/`max_inc` for net atom-count change",
        "`apply_multistep_path` issues READY candidate tokens",
        "Preliminary enumeration is optional",
        "can be called directly for a single transformation",
        "preserve its transformation and page settings",
        "Prioritize candidates plausibly expected to improve authoritative docking performance",
        "Briefly explain the expected benefit in the existing rationale",
        "The per-iteration allowance is a maximum",
        "record that scientific reason",
        "Do not add weak candidates merely to fill it",
        "Generation failures alone do not justify a short batch",
        "Reuse existing analyses",
        "unresolved question that could change candidate selection",
        "otherwise proceed to the justified docking experiment",
    ):
        assert guidance in contract
    assert "normally fill it" not in contract
    assert "experimental purpose" not in contract
    assert "consider a matched counterexample" not in contract
    assert "Do not impose an operation quota" in contract
    assert "remaining" in contract and "BUDGET_EXHAUSTED" in contract
    assert "never override them" in contract


def test_manifest_explains_product_paging_and_seed_analysis():
    from crem_agent.autonomous import _tool_manifest

    tools = _tool_manifest()["tools"]
    path = tools["apply_multistep_path"]["notes"]
    assert "zero-based product_index choices within a page" in path
    assert "match product_offset" in path and "preserve max_products" in path
    assert "nonzero offset" in path
    assert "directly without preliminary enumeration, including for a single transformation" in path
    assert "optional preliminary enumeration" in tools["apply_crem_operation"]["notes"]
    assert "does not create or submit a candidate token" in tools["apply_crem_operation"]["notes"]
    assert "advisory only" in tools["record_shortlist"]["notes"]
    assert "exact candidate_token" in tools["submit_for_docking"]["notes"]
    assert "omit iteration or use null" in tools["analyze_interactions"]["notes"]
    rollover = _flat(_load_template("rollover_prompt"))
    assert "single transformation; preliminary enumeration is optional" in rollover


def test_checkpoint_prompt_explains_json_field_shapes():
    prompt = _flat(_load_template("checkpoint_prompt"))
    assert "`current_strategy` object" in prompt
    assert "`next_step_priorities` list" in prompt
    assert "optional `important_evidence` list" in prompt
    assert "optional `in_flight` object" in prompt


def test_compact_contract_preserves_policy_without_learning_or_reporting_quotas(tmp_path):
    contract = _flat(_contract("run-1", "crem-agent call --run run-1", tmp_path))
    for obsolete in (
        "Prefer candidates that distinguish hypotheses",
        "useful matched-parent comparisons",
        "two promising parent-derived moieties",
        "retrievals are recorded as provenance",
        "Use `AGENT_STOP` only for your own scientific decision",
    ):
        assert obsolete not in contract
    assert "hypotheses for expected improvements" in contract
    assert "recorded control" in contract  # Scientific discretion is retained.
    assert "allow_agent_early_stop" not in contract
    assert "AGENT_STOP" not in contract
    assert "otherwise" in contract.lower()
    assert "Do not link molecules merely because both score well" in contract
    assert "CReM-compatible sites" in contract
    assert "record inputs, methods/parameters, package provenance, deterministic seeds" in contract
    assert "scaffold-aware splits where applicable" in contract
    assert "limitations and the decision informed" in contract
    assert contract.count("Preliminary enumeration is optional") == 1


def test_contract_allows_bounded_seed_refinement_and_limits_stopping_autonomy(tmp_path):
    contract = _flat(_contract("run-1", "crem-agent call --run run-1", tmp_path))
    assert "whether valid actions remain" in contract
    assert "Termination must follow the three permitted stop reasons" in contract
    assert "when evidence warrants stopping" not in contract
    assert "retrieve another page or refine only when needed to select credible seeds" in contract
    assert "Select directly from returned membership rows" in contract
    assert "from one bounded `query_seed_fragments` result" not in contract
    checkpoint = _flat(_load_template("checkpoint_prompt"))
    assert "using the exact `trigger` supplied by the runner" in checkpoint


@pytest.mark.parametrize("mode", [{}, {"filesystem_isolated": True}, {"local_dev": True}])
def test_manifest_multistep_example_is_bounded_valid_and_kept_out_of_contract(tmp_path, mode):
    from crem_agent.autonomous import _tool_manifest
    from crem_agent.tool_api import validate_tool_params

    entry = _tool_manifest(**mode)["tools"]["apply_multistep_path"]
    example = entry["example"]
    validate_tool_params("apply_multistep_path", example, isolated=mode.get("filesystem_isolated", False))
    assert len(json.dumps({"example": example, "example_notes": entry["example_notes"]}).encode()) < 2048
    first, second = example["steps"]
    assert first["operation"] == "grow" and second["operation"] == "link"
    for step in example["steps"]:
        assert {"operation", "radius", "fragment_row_id", "replace_ids", "parameters",
                "product_index", "product_offset", "max_products"} <= step.keys()
        assert 0 <= step["product_index"] < step["max_products"]
        assert "smiles" not in step and "second_smiles" not in step
    assert first["product_offset"] > first["product_index"]  # Page-relative, not global.
    assert second["second_source_id"] in example["source_mol_ids"]
    assert second["second_source_id"] != example["primary_parent_id"]
    assert second["replace_ids_2"]
    notes = entry["example_notes"]
    for guidance in ("Syntax only", "run constraints", "fresh event_key", "preceding product",
                     "offset to product_offset", "zero-based within that page", "second product",
                     "persisted molecule", "molecule's atom IDs"):
        assert guidance in notes
    contract = _contract("run-1", "crem-agent call --run run-1", tmp_path)
    assert "example-path-0001" not in contract and "<second_source_mol_id>" not in contract


@pytest.mark.parametrize('denied', [False, True])
@pytest.mark.parametrize('capability', [None, 'scientific-capability-'+'x'*32])
def test_claude_setup_token_is_consumed_scrubbed_and_redacted(tmp_path,monkeypatch,capsys,denied,capability):
    from crem_agent.claude_auth import TOKEN_ENV,SCRUB_ENV
    token='sk-ant-oat01-'+'synthetic_'*6
    prefix,claude,client=_environment(tmp_path)
    claude.write_text('test runtime '+SCRUB_ENV)
    monkeypatch.setenv(TOKEN_ENV,token)
    monkeypatch.setattr('crem_agent.autonomous._make_process_nondumpable',lambda:None)
    monkeypatch.setattr('crem_agent.autonomous.shutil.which',lambda name:str(client) if name=='crem-agent' else None)
    runner=AutonomousRunner(AutonomousConfig(run_id='token-run',agent='claude',model='sonnet',
        workspace=tmp_path/'work',analysis_prefix=prefix,claude_executable=claude))
    if capability:
        runner.management_token = 'management-'+'x'*32
    proxies = []
    from contextlib import contextmanager
    class Proxy:
        def __init__(self, path, upstream, run, secret):
            assert secret == capability and run == 'token-run'
            assert path == runner.session_socket and upstream == runner.socket_path
            proxies.append(self)
        @contextmanager
        def serve(self):
            try: yield self
            finally: self.closed = True
        def bind_provider(self, pid): self.pid = pid
    monkeypatch.setattr('crem_agent.session_rpc.SessionRPC', Proxy)
    assert TOKEN_ENV not in os.environ and TOKEN_ENV not in runner.environment
    class Input(io.StringIO):
        def close(self):pass
    class Process:
        pid = 12345
        stdin=Input()
        stdout=io.StringIO(json.dumps({'type':'result','session_id':'session-token-0001',
                                      'result':'accidental '+token,'is_error':False,
                                      'permission_denials':[{'tool_name':'Bash'}] if denied else []})+'\n')
        def wait(self,timeout=None):return 0
    observed=[]
    def launch(command,**kwargs):
        assert token not in repr(command)
        assert command[command.index('--allowedTools')+1] == 'Bash,Read,Write'
        assert command[command.index('--permission-mode')+1] == 'default'
        assert '--dangerously-skip-permissions' not in command
        assert kwargs['env'][TOKEN_ENV]==token and kwargs['env'][SCRUB_ENV]=='1'
        assert 'CREM_AGENT_SESSION_TOKEN' not in kwargs['env']
        observed.append(True)
        return Process()
    monkeypatch.setattr('crem_agent.autonomous.subprocess.Popen',launch)
    archived=[]
    monkeypatch.setattr(runner,'_archive_provider_event',lambda session,event,*a,**kw:archived.append(event))
    _, _, telemetry = runner._run_turn({'model':'sonnet'},'scientific task',session_token=capability)
    assert telemetry['permission_denied'] is denied
    assert observed and token not in capsys.readouterr().out
    assert token not in runner.event_log.read_text()+json.dumps(archived)
    assert token not in Process.stdin.getvalue()
    if capability:
        assert capability not in Process.stdin.getvalue()+runner.event_log.read_text()
        assert str(runner.session_socket) in Process.stdin.getvalue()
        assert proxies[0].pid == Process.pid and proxies[0].closed
    else:
        assert proxies == []


@pytest.mark.parametrize('exit_code', [0, 1])
@pytest.mark.parametrize('session_id', [None, 'claude-session-0001'])
def test_permission_denial_is_nonretryable_and_keeps_resume_state(tmp_path, monkeypatch, exit_code, session_id):
    from crem_agent.errors import ProviderPermissionError
    prefix, claude, client = _environment(tmp_path)
    monkeypatch.setattr('crem_agent.autonomous.shutil.which', lambda name: str(client))
    runner = AutonomousRunner(AutonomousConfig(
        run_id='run-1', agent='claude', model='sonnet', workspace=tmp_path/'work',
        analysis_prefix=prefix, claude_executable=claude))
    monkeypatch.setattr(runner, '_preflight_subscription', lambda: None)
    calls = []
    def call(tool, params):
        calls.append(tool)
        assert tool == 'inspect_run_state'
        return {**_active_state('sonnet'), 'agent_provider':'claude'}
    monkeypatch.setattr(runner, '_tool_call', call)
    turns = []
    def turn(*args, **kwargs):
        turns.append(True)
        return exit_code, session_id, {
            'observed_context_tokens':10, 'provider_requests':1, 'permission_denied':True}
    monkeypatch.setattr(runner, '_run_turn', turn)
    with pytest.raises(ProviderPermissionError) as failure:
        runner.run()
    assert failure.value.details == {'retryable':False, 'operator_review_required':True}
    assert turns == [True] and calls == ['inspect_run_state']
    state = json.loads(runner.state_path.read_text())
    assert state['session_id'] == session_id
    assert state['turn_count'] == 1 and state['last_exit_code'] == exit_code
    assert 'terminal_at' not in state


def test_experimental_manifest_preserves_original_and_independent_ablation():
    from crem_agent.autonomous import _tool_manifest

    original = _tool_manifest()["tools"]
    potential = _tool_manifest(search_strategy={"mode": "original", "transformation_potential": True})["tools"]
    tracked = _tool_manifest(search_strategy={"mode": "auto", "transformation_potential": False})["tools"]
    assert "get_transformation_potential" not in original
    assert "phase_decision" not in original["start_iteration"]["optional"]
    assert "get_transformation_potential" in potential
    assert potential["start_iteration"] == original["start_iteration"]
    assert "get_transformation_potential" not in tracked
    assert "phase_decision" in tracked["start_iteration"]["optional"]


@pytest.mark.parametrize("agent", ["codex", "claude"])
def test_experimental_contract_and_tool_manifest_share_effective_strategy(tmp_path, monkeypatch, agent):
    prefix, executable, client = _environment(tmp_path)
    monkeypatch.setattr("crem_agent.autonomous.shutil.which",
                        lambda name: str(client) if name == "crem-agent" else None)
    runner = AutonomousRunner(AutonomousConfig(
        run_id="run-1", model="test", workspace=tmp_path / "workspace",
        analysis_prefix=prefix, agent=agent,
        codex_executable=executable, claude_executable=executable,
    ))
    baseline = runner._write_contract()
    baseline_manifest = (runner.workspace / "tool-manifest.json").read_bytes()

    for mode, enabled in (("original", False), ("original", True), ("auto", False),
                          ("auto", True), ("scheduled", True)):
        strategy = {"mode": mode, "transformation_potential": enabled}
        if mode == "scheduled":
            strategy["exploration_fraction"] = 0.8
        contract = runner._write_contract(strategy)
        manifest = json.loads((runner.workspace / "tool-manifest.json").read_bytes())
        assert contract.startswith(baseline)
        assert (runner.workspace / "AGENT_CONTRACT.md").read_text() == contract
        assert "{{" not in contract
        assert ("## Experimental chemical-space search" in contract) == (mode != "original")
        assert ("get_transformation_potential" in contract) == enabled
        assert ("get_transformation_potential" in manifest["tools"]) == enabled
        assert ("phase_decision" in manifest["tools"]["start_iteration"]["optional"]) == (mode != "original")
        if mode == "original" and not enabled:
            assert contract == baseline
            assert (runner.workspace / "tool-manifest.json").read_bytes() == baseline_manifest
        if mode == "auto":
            assert "switch in either direction" in contract
        if mode == "scheduled":
            assert "derives the phase from successful generated dockings" in contract
        if enabled:
            assert "lower bound" in contract
            assert "exactly one of molecule_id or smiles" in manifest["tools"]["get_transformation_potential"]["notes"]
