"""Generation help stays consistent with the typed boundary and page semantics."""
from copy import deepcopy

import pytest

from crem_agent.autonomous import _tool_manifest
from crem_agent.errors import ConfigurationError
from crem_agent.local_provider import _ACTION_SCHEMA
from crem_agent.local_tools import action_schema
from crem_agent.tool_api import (PATH_STEP_REQUIRED_TYPES, PATH_STEP_OPTIONAL_TYPES,
                                 validate_tool_params)


def test_generation_examples_pass_existing_boundary_without_execution():
    manifest = _tool_manifest(filesystem_isolated=True)
    calls = manifest["phases"]["GENERATION"]["calls"]
    assert [call["tool"] for call in calls] == [
        "apply_crem_operation", "apply_multistep_path", "submit_for_docking", "dock_pending",
    ]
    for call in calls:
        validate_tool_params(call["tool"], call["example_params"], isolated=True)
        assert "fake" not in call["optional"] and "failures" not in call["types"]
    enumeration = calls[0]["example_params"]
    step = calls[1]["example_params"]["steps"][0]
    for key in ("operation", "radius", "replace_ids", "fragment_row_id", "parameters", "max_products"):
        assert step[key] == enumeration[key]
    assert step["product_offset"] == enumeration["offset"]
    assert 0 <= step["product_index"] < step["max_products"]


def test_manifest_step_fields_match_validator_and_are_not_mutable_aliases():
    manifest = _tool_manifest()
    fields = manifest["tools"]["apply_multistep_path"]["step_fields"]
    assert fields["required"] == PATH_STEP_REQUIRED_TYPES
    assert fields["optional"] == PATH_STEP_OPTIONAL_TYPES
    assert set(fields["required"]) == {"operation", "radius", "fragment_row_id"}
    assert "smiles" not in fields["required"] | fields["optional"]
    fields["required"].clear()
    fields["optional"].clear()
    path = deepcopy(manifest["phases"]["GENERATION"]["calls"][1]["example_params"])
    path["steps"][0].pop("fragment_row_id")
    with pytest.raises(ConfigurationError, match="fragment_row_id"):
        validate_tool_params("apply_multistep_path", path, isolated=True)
    assert "product_index" in _tool_manifest()["tools"]["apply_multistep_path"]["step_fields"]["optional"]


def test_local_tool_schema_points_to_bounded_generation_help():
    variants = action_schema(_ACTION_SCHEMA)["anyOf"]
    variant = next(v for v in variants if v["properties"].get("tool", {}).get("enum") == ["apply_multistep_path"])
    description = variant["properties"]["params"]["properties"]["steps"]["description"]
    assert "step_fields" in description and "phases.GENERATION" in description
