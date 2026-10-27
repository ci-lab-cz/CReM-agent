"""Optional local tool actions, using the existing scientific tool definitions."""
from .tool_api import (ALLOWED_TOOLS, ALIAS_TOOLS, RUNNER_MANAGED_TOOLS, TOOL_PARAM_SCHEMAS,
                       TOOL_PARAM_TYPES, SEED_SELECTION_REQUIRED_TYPES)
from .crem_adapter import CREM_SIZE_GUIDANCE


LOCAL_AGENT_TOOLS = ALLOWED_TOOLS - RUNNER_MANAGED_TOOLS - ALIAS_TOOLS
_TEST_ONLY_PARAMS = {"fake", "failures"}


def _json_type(kind: str) -> dict:
    if kind == "json":
        return {}
    if kind.endswith("_or_null"):
        return {"anyOf": [_json_type(kind.removesuffix("_or_null")), {"type": "null"}]}
    if kind == "object_or_array":
        return {"anyOf": [{"type": "object"}, {"type": "array"}]}
    if kind.endswith("_array"):
        return {"type": "array", "items": _json_type(kind.removesuffix("_array"))}
    if kind in {"string", "integer", "boolean", "object", "array"}:
        return {"type": kind}
    raise ValueError(f"unsupported tool parameter type: {kind}")


def action_schema(command_schema: dict) -> dict:
    variants = [command_schema]
    for name in sorted(LOCAL_AGENT_TOOLS):
        required, optional = TOOL_PARAM_SCHEMAS[name]
        fields = (required | optional) - _TEST_ONLY_PARAMS
        # Production generation requires event keys at the same RPC boundary.
        if name in {"apply_crem_operation", "apply_multistep_path"}:
            required = required | {"event_key"}
        variants.append({
            "type": "object", "additionalProperties": False,
            "required": ["action", "tool", "params", "message", "timeout_seconds"],
            "properties": {
                "action": {"type": "string", "enum": ["tool_call"]},
                "tool": {"type": "string", "enum": [name]},
                "params": {
                    "type": "object", "additionalProperties": False,
                    "required": sorted(required),
                    "properties": {key: _json_type(TOOL_PARAM_TYPES[name][key]) for key in sorted(fields)},
                },
                "message": command_schema["properties"]["message"],
                "timeout_seconds": command_schema["properties"]["timeout_seconds"],
            },
        })
        if name in {"query_compatible_fragments", "apply_crem_operation"}:
            variants[-1]["properties"]["params"]["properties"]["parameters"]["description"] = CREM_SIZE_GUIDANCE
        if name == "apply_multistep_path":
            variants[-1]["properties"]["params"]["properties"]["steps"]["description"] = (
                "See manifest tools.apply_multistep_path.step_fields; phases.GENERATION."
            )
        if name in {"apply_crem_operation", "apply_multistep_path"}:
            variants[-1]["properties"]["params"]["properties"]["event_key"] = {
                "type": "string", "minLength": 1,
            }
        if name == "select_crem_seeds":
            variants[-1]["properties"]["params"]["properties"]["selections"] = {
                "type": "array", "items": {
                    "type": "object", "additionalProperties": False,
                    "required": sorted(SEED_SELECTION_REQUIRED_TYPES),
                    "properties": {
                        **{key: _json_type(kind) for key, kind in SEED_SELECTION_REQUIRED_TYPES.items()},
                        "rationale": {"type": "string", "minLength": 1},
                        "metrics": {"type": "object"},
                    },
                },
            }
    return {"type": "object", "anyOf": variants}


TOOL_ACTION_GUIDANCE = """
You are the autonomous molecular-search agent described by AGENT_CONTRACT.md.
Respond with exactly one JSON object matching the supplied schema.
For individual scientific service calls use action=tool_call with tool, params (a JSON object),
message and timeout_seconds. Do not include command in a tool_call action. The supplied
schema describes the tool names and parameter types; the service validates chemistry,
state, nested fields and provenance. Use exactly the candidate tokens/IDs returned by
the service and supply event_key for generation. Use action=command for file inspection,
scripts, and other analysis. Command actions have action, command, message and
timeout_seconds. For yield, use those same four fields with an empty command and
a brief progress message. Never place private reasoning in message.
Never include credentials, run IDs, socket paths or session capabilities in params.
"""
