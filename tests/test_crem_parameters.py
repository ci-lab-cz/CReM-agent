"""Operation-specific size validation without a live fragment database."""
from pathlib import Path
import inspect

import pytest

from crem_agent.autonomous import _tool_manifest
from crem_agent.crem_adapter import CReMDatabase, CREM_SIZE_GUIDANCE
from crem_agent.crem_sqlite import crem
from crem_agent.errors import ConfigurationError
from crem_agent.local_provider import _ACTION_SCHEMA
from crem_agent.local_tools import action_schema


@pytest.fixture
def database():
    database = object.__new__(CReMDatabase)
    database.radius_min = 3
    database.radius_max = 5
    database.path = Path("unused-no-database-access")
    database.fragment_set = "test_set"
    database.fixed_parameters = {}
    return database


@pytest.mark.parametrize("field", ["min_size", "max_size", "min_inc", "max_inc"])
@pytest.mark.parametrize("entry", ["query", "apply", "generate"])
def test_grow_rejects_mutate_size_fields_before_worker_or_generation(database, monkeypatch, field, entry):
    def unexpected(*args, **kwargs):
        pytest.fail("invalid parameters reached database, worker or CReM generation")

    monkeypatch.setattr("crem_agent.crem_adapter.multiprocessing.get_context", unexpected)
    monkeypatch.setattr(database, "_radius_records", unexpected)
    monkeypatch.setattr(crem, "grow_mol", unexpected)
    params = {"operation": "grow", "smiles": "CCO", "radius": 3,
              "replace_ids": [0], "parameters": {field: 10}}
    with pytest.raises(ConfigurationError) as captured:
        if entry == "query":
            database.compatible_fragments(**params)
        elif entry == "apply":
            database.apply(**params, fragment_row_id=1)
        else:
            database._generate(**params, second_smiles=None, replace_ids_2=None, filter_func=None)
    message = str(captured.value)
    assert field in message and "min_atoms/max_atoms" in message
    assert "defaults 1/2" in message and "no automatic conversion" in message
    assert params["parameters"] == {field: 10}


@pytest.mark.parametrize("operation,function,size", [
    ("grow", "grow_mol", {"min_atoms": 1, "max_atoms": 6}),
    ("mutate", "mutate_mol", {"min_size": 0, "max_size": 8, "min_inc": -1, "max_inc": 3}),
    ("link", "link_mols", {"min_atoms": 2, "max_atoms": 6}),
    ("make_cycle", "make_cycle", {"min_atoms": 2, "max_atoms": 8}),
])
@pytest.mark.parametrize("explicit", [False, True])
def test_size_defaults_and_property_filters_are_not_rewritten(database, monkeypatch, operation, function, size, explicit):
    captured = {}

    def generate(*args, **kwargs):
        captured.update(kwargs)
        return iter(())

    monkeypatch.setattr(crem, function, generate)
    filters = {"mw": {"range": [0, 200]}, "logp": {"range": [-1, 3]}, "min_freq": 4}
    parameters = {**filters, **(size if explicit else {})}
    assert list(database._generate(
        operation=operation, smiles="CCO", radius=3,
        second_smiles="CCN" if operation == "link" else None,
        replace_ids=[0], replace_ids_2=[0] if operation == "link" else None,
        parameters=parameters, filter_func=None,
    )) == []
    assert all(captured[key] == (tuple(value["range"]) if isinstance(value, dict) else value)
               for key, value in parameters.items())
    for key in {"min_atoms", "max_atoms", "min_size", "max_size", "min_inc", "max_inc"}:
        if key not in parameters:
            assert key not in captured  # Keep CReM's defaults rather than inserting new bounds.
    assert parameters == {**filters, **(size if explicit else {})}


@pytest.mark.parametrize("operation,function,expected", [
    ("grow", "grow_mol", {"min_atoms": 1, "max_atoms": 2}),
    ("mutate", "mutate_mol", {"min_size": 0, "max_size": 10, "min_inc": -2, "max_inc": 2}),
    ("link", "link_mols", {"min_atoms": 1, "max_atoms": 2}),
    ("make_cycle", "make_cycle", {"min_atoms": 1, "max_atoms": 10}),
])
def test_documented_defaults_match_pinned_crem(operation, function, expected):
    signature = inspect.signature(getattr(crem, function))
    assert {name: signature.parameters[name].default for name in expected} == expected


def test_existing_control_rejections_remain_early(database, monkeypatch):
    monkeypatch.setattr("crem_agent.crem_adapter.multiprocessing.get_context",
                        lambda *args: pytest.fail("worker started"))
    with pytest.raises(ConfigurationError, match="deterministic controls"):
        database.compatible_fragments(operation="grow", smiles="CCO", radius=3,
                                      replace_ids=[0], parameters={"seed": 1})


def test_size_help_reaches_manifest_and_local_action_schema():
    manifest = _tool_manifest()
    assert CREM_SIZE_GUIDANCE in manifest["tools"]["query_compatible_fragments"]["notes"]
    variants = action_schema(_ACTION_SCHEMA)["anyOf"]
    for name in ("query_compatible_fragments", "apply_crem_operation"):
        variant = next(v for v in variants if v["properties"].get("tool", {}).get("enum") == [name])
        parameters = variant["properties"]["params"]["properties"]["parameters"]
        assert parameters["description"] == CREM_SIZE_GUIDANCE
        assert parameters["anyOf"] == [{"type": "object"}, {"type": "null"}]
