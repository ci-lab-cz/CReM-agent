from __future__ import annotations

import json
from pathlib import Path

from .analysis import get_pose_atoms, inspect_pose, inspect_target
from .chemistry import canonical_smiles, filter_reasons, properties
from .errors import ConfigurationError, InvalidArgumentsError
from .repository import validate_rejection_reason
from .service import AgentService
from .util import file_sha256, resolve_run_path


ALLOWED_TOOLS = frozenset({
    "inspect_run_state", "resume_run", "inspect_crem_db", "query_seed_fragments", "sample_seed_fragments", "get_seed_fragment",
    "select_crem_seeds", "finalize_initial_seeds", "introduce_seed", "inspect_fragment", "inspect_atoms", "query_compatible_fragments",
    "apply_crem_operation", "apply_multistep_path", "get_candidate_properties",
    "filter_candidates", "deduplicate_candidates", "start_iteration",
    "record_hypothesis", "conclude_hypothesis", "record_rejection", "reject_candidate_token", "record_shortlist",
    "record_environment_snapshot", "record_service_environment_snapshot", "record_analysis_environment",
    "record_custom_analysis", "submit_for_docking", "dock_pending",
    "dock_seeds", "get_docking_results", "list_successful_molecules", "list_best_molecules",
    "inspect_molecule", "inspect_pose", "get_pose_atoms", "inspect_target", "analyze_interactions",
    "get_interaction_details",
    "get_budget_status", "get_search_diagnostics", "get_modes_status", "get_mode_members", "get_top100_status", "finish_iteration", "record_agent_state",
    "register_provider_session", "archive_provider_event", "get_provider_usage", "get_current_handoff", "list_ready_candidates",
    "record_open_iteration_checkpoint", "retire_provider_session",
    "list_provider_sessions", "search_session_history", "get_session_history_page",
    "stop_run", "summary",
})
RUNNER_MANAGED_TOOLS = frozenset({
    "register_provider_session", "archive_provider_event", "get_provider_usage",
    "retire_provider_session",
})


def _schema(required: str = "", optional: str = "") -> tuple[frozenset[str], frozenset[str]]:
    return frozenset(required.split()), frozenset(optional.split())


TOOL_PARAM_SCHEMAS = {
    "get_modes_status": _schema(),
    "get_mode_members": _schema("representative", "limit cursor"),
    "get_search_diagnostics": _schema(optional="window_evaluations limit"),
    "list_ready_candidates": _schema("iteration", "limit cursor"),
    **{name: _schema() for name in (
        "inspect_run_state", "resume_run", "inspect_crem_db", "get_budget_status",
        "get_top100_status", "get_current_handoff", "get_provider_usage", "summary",
    )},
    "query_seed_fragments": _schema(optional="limit offset min_frequency filters smarts"),
    "sample_seed_fragments": _schema(optional="limit min_frequency sampling_seed filters smarts"),
    "get_seed_fragment": _schema("fragment_id membership_row_id"),
    "select_crem_seeds": _schema("selections"),
    "finalize_initial_seeds": _schema(),
    "introduce_seed": _schema("iteration event_key fragment_id membership_row_id rationale"),
    "inspect_fragment": _schema("fragment_id radius"),
    "inspect_atoms": _schema("smiles"),
    "query_compatible_fragments": _schema(
        "operation smiles radius", "second_smiles replace_ids replace_ids_2 parameters limit offset fragment_smarts"
    ),
    "apply_crem_operation": _schema(
        "operation smiles radius fragment_row_id",
        "second_smiles replace_ids replace_ids_2 protected_ids protected_ids_2 parameters max_products offset iteration scope event_key",
    ),
    "apply_multistep_path": _schema(
        "steps", "primary_parent_id source_mol_ids candidate_token iteration event_key"
    ),
    "get_candidate_properties": _schema("smiles"),
    "filter_candidates": _schema("smiles", "iteration rejection_contexts"),
    "deduplicate_candidates": _schema("smiles", "iteration rejection_contexts"),
    "start_iteration": _schema(optional="observation"),
    "record_hypothesis": _schema("iteration hypothesis expected references"),
    "conclude_hypothesis": _schema("hypothesis_id status conclusion"),
    "record_rejection": _schema(
        "iteration reason details", "smiles hypothesis_id candidate_token event_key path"
    ),
    "reject_candidate_token": _schema(
        "candidate_token reason details", "hypothesis_id event_key"
    ),
    "record_shortlist": _schema("iteration candidates"),
    "record_environment_snapshot": _schema("rationale", "iteration"),
    "record_service_environment_snapshot": _schema("rationale", "iteration"),
    "record_analysis_environment": _schema("rationale packages provenance", "iteration"),
    "record_custom_analysis": _schema(
        "analysis_type parameters result provenance", "mol_id iteration artifact_ids"
    ),
    "submit_for_docking": _schema(
        "iteration hypothesis_id candidate_token rationale expected_effect", "event_key"
    ),
    "dock_pending": _schema("iteration", "fake failures"),
    "dock_seeds": _schema(optional="fake failures"),
    "get_docking_results": _schema(optional="limit generated_only offset"),
    "list_successful_molecules": _schema(optional="limit generated_only offset"),
    "list_best_molecules": _schema(optional="limit generated_only offset"),
    "inspect_molecule": _schema("mol_id"),
    "inspect_pose": _schema("mol_id"),
    "get_pose_atoms": _schema("mol_id", "limit offset"),
    "inspect_target": _schema(optional="receptor"),
    "analyze_interactions": _schema("mol_id", "interactions iteration receptor"),
    "get_interaction_details": _schema(
        "analysis_id", "view protein_residue interaction cursor limit"
    ),
    "finish_iteration": _schema("iteration observation conclusion ranking_method state"),
    "record_agent_state": _schema("iteration observation conclusion ranking_method state"),
    "register_provider_session": _schema(
        "session_id provider model", "session_token tool_surface"
    ),
    "archive_provider_event": _schema(
        "session_id event recorded_at event_key provider_invocation_id",
        "provider_turn_index",
    ),
    "list_provider_sessions": _schema(optional="limit cursor"),
    "search_session_history": _schema(
        "query", "session_id iteration tool mol_id hypothesis_id limit cursor"
    ),
    "get_session_history_page": _schema("session_id", "cursor limit max_bytes"),
    "record_open_iteration_checkpoint": _schema(
        "iteration trigger state", "observed_context_tokens provider_requests"
    ),
    "retire_provider_session": _schema("session_id reason"),
    "stop_run": _schema("reason", "detail"),
}

# This boundary schema rejects wrong JSON shapes before Python, SQLite, or CReM
# implementation details can turn a recoverable bad agent action into an internal error.
TOOL_PARAM_TYPES = {
    "introduce_seed": {"iteration":"integer","event_key":"string","fragment_id":"integer",
                       "membership_row_id":"integer","rationale":"string"},
    "get_mode_members": {"representative": "object", "limit": "integer", "cursor": "string_or_null"},
    "get_search_diagnostics": {"window_evaluations": "integer", "limit": "integer"},
    "list_ready_candidates": {"iteration": "integer", "limit": "integer", "cursor": "string_or_null"},
    "query_seed_fragments": {"limit": "integer", "offset": "integer", "min_frequency": "integer",
                             "filters":"object_or_null", "smarts":"string_or_null"},
    "sample_seed_fragments": {"limit":"integer", "min_frequency":"integer", "sampling_seed":"integer",
                              "filters":"object_or_null", "smarts":"string_or_null"},
    "get_seed_fragment": {"fragment_id":"integer", "membership_row_id":"integer"},
    "select_crem_seeds": {"selections": "array"},
    "inspect_fragment": {"fragment_id": "integer", "radius": "integer"},
    "inspect_atoms": {"smiles": "string"},
    "query_compatible_fragments": {"operation": "string", "smiles": "string", "radius": "integer", "second_smiles": "string_or_null", "replace_ids": "integer_array_or_null", "replace_ids_2": "integer_array_or_null", "parameters": "object_or_null", "limit": "integer", "offset": "integer", "fragment_smarts": "string_or_null"},
    "apply_crem_operation": {"operation": "string", "smiles": "string", "radius": "integer", "fragment_row_id": "integer", "second_smiles": "string_or_null", "replace_ids": "integer_array_or_null", "replace_ids_2": "integer_array_or_null", "protected_ids": "integer_array_or_null", "protected_ids_2": "integer_array_or_null", "parameters": "object_or_null", "max_products": "integer", "offset": "integer", "iteration": "integer_or_null", "scope": "string_or_null", "event_key": "string_or_null"},
    "apply_multistep_path": {"steps": "object_array", "primary_parent_id": "string_or_null", "source_mol_ids": "string_array_or_null", "candidate_token": "string_or_null", "iteration": "integer_or_null", "event_key": "string_or_null"},
    "get_candidate_properties": {"smiles": "string"},
    "filter_candidates": {"smiles": "string_array", "iteration": "integer_or_null", "rejection_contexts": "object_array"},
    "deduplicate_candidates": {"smiles": "string_array", "iteration": "integer_or_null", "rejection_contexts": "object_array"},
    "start_iteration": {"observation": "string_or_null"},
    "record_hypothesis": {"iteration": "integer", "hypothesis": "string", "expected": "string", "references": "object_or_array"},
    "conclude_hypothesis": {"hypothesis_id": "integer", "status": "string", "conclusion": "string"},
    "record_rejection": {"iteration": "integer", "reason": "string", "details": "object", "smiles": "string_or_null", "hypothesis_id": "integer_or_null", "candidate_token": "string_or_null", "event_key": "string_or_null", "path": "object_array_or_null"},
    "reject_candidate_token": {"candidate_token": "string", "reason": "string", "details": "object", "hypothesis_id": "integer_or_null", "event_key": "string_or_null"},
    "record_shortlist": {"iteration": "integer", "candidates": "object_array"},
    "record_environment_snapshot": {"rationale": "string", "iteration": "integer_or_null"},
    "record_service_environment_snapshot": {"rationale": "string", "iteration": "integer_or_null"},
    "record_analysis_environment": {"rationale": "string", "packages": "object_array", "provenance": "object", "iteration": "integer_or_null"},
    "record_custom_analysis": {"analysis_type": "string", "parameters": "object", "result": "object_or_array", "provenance": "object", "mol_id": "string_or_null", "iteration": "integer_or_null", "artifact_ids": "string_array_or_null"},
    "submit_for_docking": {"iteration": "integer", "hypothesis_id": "integer_or_null", "candidate_token": "string", "rationale": "string", "expected_effect": "string", "event_key": "string_or_null"},
    "dock_pending": {"iteration": "integer", "fake": "boolean", "failures": "string_array_or_null"},
    "dock_seeds": {"fake": "boolean", "failures": "string_array_or_null"},
    "get_docking_results": {"limit": "integer", "generated_only": "boolean", "offset": "integer"},
    "list_successful_molecules": {"limit": "integer", "generated_only": "boolean", "offset": "integer"},
    "list_best_molecules": {"limit": "integer", "generated_only": "boolean", "offset": "integer"},
    "inspect_molecule": {"mol_id": "string"}, "inspect_pose": {"mol_id": "string"},
    "get_pose_atoms": {"mol_id": "string", "limit": "integer", "offset": "integer"},
    "inspect_target": {"receptor": "string_or_null"},
    "analyze_interactions": {"mol_id": "string", "interactions": "json", "iteration": "integer_or_null", "receptor": "string_or_null"},
    "get_interaction_details": {"analysis_id": "integer", "view": "string", "protein_residue": "string_or_null", "interaction": "string_or_null", "cursor": "string_or_null", "limit": "integer"},
    "finish_iteration": {"iteration": "integer", "observation": "string", "conclusion": "string", "ranking_method": "object_or_null", "state": "object"},
    "record_agent_state": {"iteration": "integer", "observation": "string", "conclusion": "string", "ranking_method": "object_or_null", "state": "object"},
    "register_provider_session": {"session_id": "string", "provider": "string", "model": "string", "session_token": "string_or_null", "tool_surface": "string_or_null"},
    "archive_provider_event": {"session_id": "string", "event": "json", "recorded_at": "string", "event_key": "string", "provider_invocation_id": "string", "provider_turn_index": "integer_or_null"},
    "list_provider_sessions": {"limit": "integer", "cursor": "string_or_null"},
    "search_session_history": {"query": "string", "session_id": "string_or_null", "iteration": "integer_or_null", "tool": "string_or_null", "mol_id": "string_or_null", "hypothesis_id": "integer_or_null", "limit": "integer", "cursor": "string_or_null"},
    "get_session_history_page": {"session_id": "string", "cursor": "string_or_null", "limit": "integer", "max_bytes": "integer"},
    "record_open_iteration_checkpoint": {"iteration": "integer", "trigger": "string", "state": "object", "observed_context_tokens": "integer_or_null", "provider_requests": "integer_or_null"},
    "retire_provider_session": {"session_id": "string", "reason": "string"},
    "stop_run": {"reason": "string", "detail": "string_or_null"},
}


def _matches_param_type(value: object, expected: str) -> bool:
    if expected == "json":
        return True
    if expected.endswith("_or_null"):
        return value is None or _matches_param_type(value, expected.removesuffix("_or_null"))
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object_or_array":
        return isinstance(value, (dict, list))
    if expected.endswith("_array"):
        item_type = expected.removesuffix("_array")
        return isinstance(value, list) and all(_matches_param_type(item, item_type) for item in value)
    raise AssertionError(f"unknown typed RPC schema: {expected}")


def _validate_path_steps(steps: list[dict]) -> None:
    required = {"operation": "string", "radius": "integer", "fragment_row_id": "integer"}
    optional = {
        "second_smiles": "string_or_null", "second_source_id": "string_or_null",
        "replace_ids": "integer_array_or_null", "replace_ids_2": "integer_array_or_null",
        "protected_ids": "integer_array_or_null", "protected_ids_2": "integer_array_or_null",
        "parameters": "object_or_null", "max_products": "integer",
        "product_offset": "integer", "product_index": "integer",
    }
    for index, step in enumerate(steps, 1):
        missing = set(required) - step.keys()
        unknown = step.keys() - set(required) - set(optional)
        if missing or unknown:
            raise ConfigurationError(
                f"apply_multistep_path.steps[{index}] has missing {sorted(missing)} "
                f"or unknown {sorted(unknown)} fields"
            )
        for name, expected in {**required, **optional}.items():
            if name in step and not _matches_param_type(step[name], expected):
                raise ConfigurationError(
                    f"apply_multistep_path.steps[{index}].{name} must be {expected.replace('_', ' ')}"
                )

_ACTIVE_RUN_REQUIRED_TOOLS = frozenset({
    "select_crem_seeds", "finalize_initial_seeds", "introduce_seed", "apply_multistep_path", "start_iteration",
    "record_hypothesis", "conclude_hypothesis", "record_rejection", "reject_candidate_token",
    "record_shortlist", "record_environment_snapshot",
    "record_service_environment_snapshot", "record_analysis_environment",
    "submit_for_docking", "dock_pending", "dock_seeds", "finish_iteration",
    "record_agent_state",
    "register_provider_session", "record_open_iteration_checkpoint",
    "retire_provider_session",
})
MUTATING_TOOLS = _ACTIVE_RUN_REQUIRED_TOOLS | frozenset({
    "apply_crem_operation", "record_custom_analysis", "analyze_interactions", "stop_run",
})
_ITERATION_STAT_TOOLS = frozenset({
    "apply_crem_operation", "filter_candidates", "deduplicate_candidates",
})


def validate_tool_params(tool: str, params: dict, *, isolated: bool = False) -> None:
    if tool not in ALLOWED_TOOLS:
        raise ConfigurationError(f"unknown or disallowed tool: {tool}")
    if not isinstance(params, dict):
        raise ConfigurationError("params must be a JSON object")
    required, optional = TOOL_PARAM_SCHEMAS[tool]
    missing = required - params.keys()
    unknown = params.keys() - required - optional
    if missing:
        raise ConfigurationError(f"missing required parameters for {tool}: {sorted(missing)}")
    if unknown:
        raise ConfigurationError(f"unknown parameters for {tool}: {sorted(unknown)}")
    if tool in {"filter_candidates", "deduplicate_candidates"} and not isinstance(params["smiles"], list):
        raise InvalidArgumentsError(f"{tool}.smiles must be a list of SMILES strings")
    if tool in {"filter_candidates", "deduplicate_candidates"} and any(
        not isinstance(smi, str) for smi in params["smiles"]
    ):
        raise InvalidArgumentsError(f"{tool}.smiles must contain only strings")
    if tool == "get_candidate_properties" and not isinstance(params["smiles"], str):
        raise InvalidArgumentsError("get_candidate_properties.smiles must be a single SMILES string")
    if tool == "inspect_fragment" and (
        not isinstance(params["radius"], int) or isinstance(params["radius"], bool)
    ):
        raise InvalidArgumentsError("inspect_fragment.radius must be an integer")
    if tool == "select_crem_seeds":
        selections = params["selections"]
        if not isinstance(selections, list):
            raise ConfigurationError("select_crem_seeds.selections must be a list")
        for selection in selections:
            if not isinstance(selection, dict):
                raise ConfigurationError("each seed selection must be an object")
            fragment_id = selection.get("fragment_id")
            membership_row_id = selection.get("membership_row_id")
            rationale = selection.get("rationale")
            if (
                isinstance(fragment_id, bool) or not isinstance(fragment_id, int)
                or isinstance(membership_row_id, bool) or not isinstance(membership_row_id, int)
                or not isinstance(rationale, str) or not rationale.strip()
            ):
                raise ConfigurationError(
                    "each seed selection requires integer fragment_id, integer membership_row_id, "
                    "and a non-empty string rationale"
                )
    if tool == "apply_multistep_path" and any(
        isinstance(step, dict) and "stereoisomer_smiles" in step for step in params["steps"]
    ):
        raise ConfigurationError("path stereochemistry is assigned automatically")
    for name, expected in TOOL_PARAM_TYPES.get(tool, {}).items():
        if name in params and not _matches_param_type(params[name], expected):
            raise ConfigurationError(f"{tool}.{name} must be {expected.replace('_', ' ')}")
    if tool == "get_mode_members":
        from .modes import validate_membership_params
        validate_membership_params(**params)
    if tool == "get_search_diagnostics":
        for name, maximum in (("window_evaluations", 200), ("limit", 10)):
            if name in params and not 1 <= params[name] <= maximum:
                raise ConfigurationError(f"{name} must be an integer from 1 to {maximum}")
    if tool == "apply_multistep_path":
        _validate_path_steps(params["steps"])
    if tool == "record_rejection":
        validate_rejection_reason(params["reason"])
    if tool == "reject_candidate_token":
        validate_rejection_reason(params["reason"])
    if isolated:
        if tool in {"apply_crem_operation", "apply_multistep_path"} and not params.get("event_key"):
            raise ConfigurationError(f"{tool} requires event_key in isolated production mode")
        if tool in {"dock_pending", "dock_seeds"} and ({"fake", "failures"} & params.keys()):
            raise ConfigurationError("isolated docking cannot select fake/test adapters")
        if tool == "inspect_target" and params:
            raise ConfigurationError("inspect_target accepts no filesystem path in isolated mode")
        if tool == "analyze_interactions" and "receptor" in params:
            raise ConfigurationError("analyze_interactions cannot select a filesystem path in isolated mode")
        if tool in {"finish_iteration", "record_agent_state"}:
            state = params.get("state")
            if not isinstance(state, dict):
                raise ConfigurationError("finish_iteration.state must be a JSON object")
            missing_state = {"current_strategy", "next_step_priorities"} - state.keys()
            if missing_state:
                raise ConfigurationError(
                    "isolated finish_iteration.state is missing required fields: "
                    f"{sorted(missing_state)}"
                )
            if not isinstance(state["current_strategy"], dict):
                raise ConfigurationError("finish_iteration.state.current_strategy must be an object")
            if not isinstance(state["next_step_priorities"], list):
                raise ConfigurationError("finish_iteration.state.next_step_priorities must be a list")


def tool_mutates(tool: str, params: dict) -> bool:
    """Return whether a successful tool call can modify authoritative run state."""
    return tool in MUTATING_TOOLS or (
        tool in _ITERATION_STAT_TOOLS and params.get("iteration") is not None
    )


def _rejection_contexts(params: dict, count: int) -> list[dict]:
    contexts = params.pop("rejection_contexts", None)
    if contexts is None:
        return [{} for _ in range(count)]
    if not isinstance(contexts, list) or len(contexts) != count:
        raise ConfigurationError("rejection_contexts must be a list aligned with smiles")
    allowed = {"candidate_token", "event_key", "hypothesis_id", "path"}
    for context in contexts:
        if not isinstance(context, dict) or set(context) - allowed:
            raise ConfigurationError(
                "each rejection context must contain only candidate_token, event_key, hypothesis_id, and path"
            )
    return contexts


def _owned_input(service: AgentService, role: str) -> Path:
    from .schema import connect

    with connect(service.db_path, readonly=True) as conn:
        row = conn.execute("SELECT original_path FROM run_input_files WHERE role=?", (role,)).fetchone()
    if row is None:
        raise ConfigurationError(f"run has no archived {role}")
    return resolve_run_path(service.db_path.parent, row[0])


def _owned_analysis_input(service: AgentService, logical_name: str) -> Path | None:
    """Resolve one immutable analysis input recorded by the run boundary manifest."""
    relative = Path(logical_name)
    if (
        relative.is_absolute()
        or not relative.parts
        or "\\" in logical_name
        or any(part in {"", ".", ".."} for part in relative.parts)
    ):
        raise ConfigurationError("isolated run analysis-input name is invalid")
    manifest_path = service.db_path.parent / "metadata" / "boundary.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError) as exc:
        raise ConfigurationError("isolated run boundary manifest is unreadable or invalid") from exc
    entries = manifest.get("analysis_inputs", [])
    if not isinstance(entries, list):
        raise ConfigurationError("isolated run analysis-input manifest is invalid")
    matches = [
        item for item in entries
        if isinstance(item, dict) and item.get("logical_name") == logical_name
    ]
    if not matches:
        return None
    if len(matches) != 1:
        raise ConfigurationError(f"isolated run has ambiguous archived {logical_name}")
    expected_hash = matches[0].get("sha256")
    path = resolve_run_path(
        service.db_path.parent, Path("inputs") / "analysis" / relative, strict=False
    )
    if not path.is_file() or file_sha256(path) != expected_hash:
        raise ConfigurationError(f"archived analysis input differs from initialization: {logical_name}")
    return path


def _pose_analysis_protein(
    service: AgentService, *, isolated: bool,
) -> tuple[Path | None, str | None]:
    config = json.loads(service.metadata["config_json"])
    if isolated:
        protein_h = _owned_analysis_input(service, "protein_h.pdb")
        if protein_h is not None:
            return protein_h, "protein_h.pdb"
        return _owned_input(service, "receptor"), "receptor"
    receptor_value = config.get("receptor")
    if not receptor_value:
        return None, None
    receptor = Path(receptor_value)
    if not receptor.is_absolute():
        receptor = resolve_run_path(service.db_path.parent, receptor)
    return receptor, "receptor"


def dispatch_tool(service: AgentService, tool: str, params: dict, *, isolated: bool = False):
    validate_tool_params(tool, params, isolated=isolated)
    if tool in _ACTIVE_RUN_REQUIRED_TOOLS or (
        tool in _ITERATION_STAT_TOOLS and params.get("iteration") is not None
    ):
        service.require_active_run()
    p = dict(params)
    if tool in {"inspect_run_state", "resume_run"}:
        return service.inspect_run_state()
    if tool == "get_current_handoff":
        return service.get_current_handoff()
    if tool == "list_ready_candidates":
        return service.list_ready_candidates(**p)
    if tool == "record_open_iteration_checkpoint":
        return service.record_open_iteration_checkpoint(**p)
    if tool == "retire_provider_session":
        return service.retire_provider_session(p["session_id"], reason=p["reason"])
    if tool == "register_provider_session":
        return service.register_provider_session(**p)
    if tool == "archive_provider_event":
        return service.archive_provider_event(**p)
    if tool == "get_provider_usage":
        return service.provider_usage()
    if tool == "list_provider_sessions":
        return service.list_provider_sessions(**p)
    if tool == "search_session_history":
        return service.search_session_history(**p)
    if tool == "get_session_history_page":
        return service.get_session_history_page(**p)
    if tool == "inspect_crem_db":
        return service.crem.inspect()
    if tool == "query_seed_fragments":
        return service.crem.seed_fragments(**p)
    if tool == "sample_seed_fragments":
        p.setdefault("sampling_seed", service.metadata["random_seed"])
        return service.crem.sample_seed_fragments(**p)
    if tool == "get_seed_fragment":
        return service.crem.get_seed_fragment(**p)
    if tool == "select_crem_seeds":
        return service.select_crem_seeds(p["selections"])
    if tool == "finalize_initial_seeds":
        return service.finalize_initial_seeds()
    if tool == "introduce_seed":
        return service.introduce_seed(**p)
    if tool == "inspect_fragment":
        return service.crem.inspect_fragment(**p)
    if tool == "inspect_atoms":
        return service.crem.inspect_atoms(**p)
    if tool == "query_compatible_fragments":
        return service.crem.compatible_fragments(**p)
    if tool == "apply_crem_operation":
        return service.apply_crem_operation(**p)
    if tool == "apply_multistep_path":
        return service.apply_path(**p)
    if tool == "get_candidate_properties":
        return properties(p["smiles"]).to_dict()
    if tool == "filter_candidates":
        out = []
        iteration = p.pop("iteration", None)
        contexts = _rejection_contexts(p, len(p["smiles"]))
        if iteration is None and any(contexts):
            raise ConfigurationError("rejection_contexts require an iteration")
        limits = service._limits()
        for smi in p["smiles"]:
            try:
                can = canonical_smiles(smi)
                props = properties(can)
                reasons = filter_reasons(props, limits)
                out.append({"smiles": can, "properties": props.to_dict(), "accepted": not reasons, "reasons": reasons})
            except ChemistryError as exc:
                out.append({"smiles": smi, "accepted": False, "reasons": ["INVALID_STRUCTURE"], "error": str(exc)})
        if iteration is not None:
            events = []
            for item, context in zip(out, contexts):
                if item["accepted"]:
                    continue
                reason = "INVALID_STRUCTURE" if "INVALID_STRUCTURE" in item["reasons"] else "PHYSICOCHEM_FILTER"
                details = {"filter_reasons": item["reasons"]}
                if "error" in item:
                    details["error"] = item["error"]
                events.append({
                    "iteration": iteration, "reason": reason, "details": details,
                    "smiles": item["smiles"], **context,
                })
            service.repo.record_rejection_events(events)
        return out
    if tool == "deduplicate_candidates":
        iteration = p.pop("iteration", None)
        contexts = _rejection_contexts(p, len(p["smiles"]))
        if iteration is None and any(contexts):
            raise ConfigurationError("rejection_contexts require an iteration")
        known = service.repo.known_smiles()
        accepted, duplicates, invalid = [], [], []
        duplicate_events = []
        invalid_events = []
        for index, smi in enumerate(p["smiles"]):
            try:
                can = canonical_smiles(smi)
            except ChemistryError as exc:
                invalid.append({"smiles": smi, "error": str(exc)})
                invalid_events.append((smi, contexts[index], str(exc)))
                continue
            if can in known or can in accepted:
                duplicates.append(can)
                duplicate_events.append((can, contexts[index]))
            else:
                accepted.append(can)
        if iteration is not None:
            service.repo.record_rejection_events([
                {"iteration": iteration, "reason": "DUPLICATE",
                 "details": {"detected_by": "deduplicate_candidates"}, "smiles": can, **context}
                for can, context in duplicate_events
            ] + [
                {"iteration": iteration, "reason": "INVALID_STRUCTURE",
                 "details": {"detected_by": "deduplicate_candidates", "error": error},
                 "smiles": smi, **context}
                for smi, context, error in invalid_events
            ])
        return {"accepted": accepted, "duplicates": duplicates, "invalid": invalid}
    if tool == "start_iteration":
        return service.start_iteration(**p)
    if tool == "record_hypothesis":
        return {"hypothesis_id": service.repo.record_hypothesis(**p)}
    if tool == "conclude_hypothesis":
        service.repo.conclude_hypothesis(**p)
        return {"updated": True}
    if tool == "record_rejection":
        return {"rejection_id": service.repo.record_rejection_event(**p)}
    if tool == "reject_candidate_token":
        return service.reject_candidate_token(**p)
    if tool == "record_shortlist":
        return {"stored": service.record_shortlist(**p)}
    if tool == "record_environment_snapshot":
        return service.record_environment_snapshot(**p)
    if tool == "record_service_environment_snapshot":
        return service.record_service_environment_snapshot(**p)
    if tool == "record_analysis_environment":
        return service.record_analysis_environment(**p)
    if tool == "record_custom_analysis":
        return service.record_custom_analysis(**p)
    if tool == "submit_for_docking":
        return {"mol_id": service.submit_for_docking(**p)}
    if tool == "dock_pending":
        return service.dock_pending(**p)
    if tool == "dock_seeds":
        return service.dock_seeds(**p)
    if tool == "get_docking_results":
        return service.repo.best_molecules(**p)
    if tool in {"list_successful_molecules", "list_best_molecules"}:
        return service.repo.best_molecules(**p)
    if tool == "inspect_molecule":
        return service.repo.molecule_summary(**p)
    if tool == "inspect_pose":
        protein, logical_name = _pose_analysis_protein(service, isolated=isolated)
        return inspect_pose(
            service.repo, **p, protein=protein, protein_logical_name=logical_name,
            score_direction=service.metadata["docking_score_direction"],
        )
    if tool == "get_pose_atoms":
        protein, logical_name = _pose_analysis_protein(service, isolated=isolated)
        return get_pose_atoms(
            service.repo, **p, protein=protein, protein_logical_name=logical_name,
        )
    if tool == "inspect_target":
        if isolated:
            if p:
                raise ConfigurationError("inspect_target accepts no filesystem path in isolated mode")
            config = json.loads(service.metadata["config_json"])
            docking_config = _owned_input(service, "docking_config") if config.get("docking_config") else None
            return inspect_target(_owned_input(service, "receptor"), docking_config)
        config = json.loads(service.metadata["config_json"])
        receptor_value = p.get("receptor") or config.get("receptor") or ""
        receptor = (Path(receptor_value) if Path(receptor_value).is_absolute()
                    else resolve_run_path(service.db_path.parent, receptor_value))
        docking_value = config.get("docking_config")
        docking_config = None if not docking_value else (
            Path(docking_value) if Path(docking_value).is_absolute()
            else resolve_run_path(service.db_path.parent, docking_value)
        )
        return inspect_target(receptor, docking_config)
    if tool == "analyze_interactions":
        if isolated and "receptor" in p:
            raise ConfigurationError("analyze_interactions cannot select a filesystem path in isolated mode")
        config = json.loads(service.metadata["config_json"])
        receptor_value = p.pop("receptor", None) or config.get("receptor") or ""
        if isolated:
            protein_h = _owned_analysis_input(service, "protein_h.pdb")
            receptor = protein_h or _owned_input(service, "receptor")
            receptor_logical_name = "protein_h.pdb" if protein_h is not None else "receptor"
        else:
            receptor = (
                Path(receptor_value) if Path(receptor_value).is_absolute()
                else resolve_run_path(service.db_path.parent, receptor_value)
            )
            receptor_logical_name = None
        return service.analyze_interactions(
            receptor=receptor, receptor_logical_name=receptor_logical_name, **p
        )
    if tool == "get_interaction_details":
        return service.get_interaction_details(**p)
    if tool == "get_budget_status":
        return service.repo.budget_status()
    if tool == "get_modes_status":
        return service.repo.modes_status()
    if tool == "get_mode_members":
        return service.repo.mode_members(**p)
    if tool == "get_search_diagnostics":
        return service.repo.search_diagnostics(**p)
    if tool == "get_top100_status":
        return service.top_status()
    if tool in {"finish_iteration", "record_agent_state"}:
        return service.finish_iteration(**p)
    if tool == "stop_run":
        return service.stop_run(**p)
    if tool == "summary":
        return service.summary()
    raise AssertionError(f"allowlisted tool lacks a dispatcher: {tool}")
