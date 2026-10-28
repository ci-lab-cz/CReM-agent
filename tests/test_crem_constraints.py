import json
from dataclasses import replace
from pathlib import Path

import pytest

from crem_agent.cli import build_parser, main
from crem_agent.config import RunConfig
from crem_agent.crem_adapter import CReMDatabase, _compatible_query_worker
from crem_agent.errors import ConfigurationError
from crem_agent.schema import connect
from crem_agent.service import AgentService, initialize_run
from crem_agent.util import canonical_json


DB = Path(__file__).parents[1] / "v2.db"
SET = "chembl33_sa25_noalerts"
POLICY = {"grow": {"min_atoms": 2, "max_atoms": 4, "min_freq": 7}}


@pytest.fixture
def database():
    return CReMDatabase(DB, SET, 4, 4, fixed_parameters=POLICY)


@pytest.mark.parametrize("changes", [
    {"radius_min": 0}, {"radius_min": 5, "radius_max": 3}, {"radius_max": 6},
    {"crem_parameters": {"grow": {"db_name": "other.db"}}},
    {"crem_parameters": {"grow": {"min_atoms": 4, "max_atoms": 2}}},
    {"crem_parameters": {"grow": {"min_atoms": "2"}}},
    {"crem_parameters": {"grow": {"min_atoms": True}}},
    {"crem_parameters": {"grow": {"min_freq": -1}}},
    {"crem_parameters": {"grow": {"max_rel_size": float("nan")}}},
    {"crem_parameters": {"grow": []}},
    {"crem_parameters": {"unknown": {}}},
])
def test_invalid_user_constraints_rejected(tmp_path, changes):
    with pytest.raises(ConfigurationError):
        replace(RunConfig(output_db=tmp_path / "run.db", crem_db=DB), **changes).validate()


def test_cli_passes_constraints_to_initialization(tmp_path, monkeypatch):
    captured = {}

    def initialize(config, seeds):
        captured["config"] = config
        return {}

    monkeypatch.setattr("crem_agent.cli._initialize", initialize)
    assert main(["initialize_run", "--output", str(tmp_path / "run.db"),
                 "--crem-db", str(DB), "--crem-radius", "4",
                 "--crem-parameters", json.dumps(POLICY)]) == 0
    config = captured["config"]
    config.validate()
    assert config.radius_min == config.radius_max == 4
    assert config.crem_parameters == POLICY
    arguments = [
        "isolated-run", "--run", "test", "--workspace-root", str(tmp_path),
        "--state-root", str(tmp_path / "state"), "--crem-db", str(DB),
        "--model", "test-model", "--crem-radius", "4",
        "--crem-parameters", json.dumps(POLICY),
    ]
    args = build_parser().parse_args(arguments)
    assert args.crem_radius == 4 and args.crem_parameters == POLICY
    monkeypatch.setattr("crem_agent.cli._run_isolated", lambda config: captured.update(isolated=config) or {})
    assert main(arguments) == 0
    assert captured["isolated"].run_config.crem_parameters == POLICY
    assert captured["isolated"].run_config.radius_min == captured["isolated"].run_config.radius_max == 4


def test_fixed_radius_also_selects_and_validates_seed_table(database):
    assert database.inspect()["allowed_radii"] == [4]
    row = database.seed_fragments(limit=1)[0]
    assert row["membership_radius"] == 4
    assert database.seed_fragment(row["fragment_id"], row["membership_row_id"])["membership_radius"] == 4
    for radius in (3, 5):
        with pytest.raises(ConfigurationError, match="no fallback"):
            database.inspect_fragment(row["fragment_id"], radius)


def test_effective_parameters_inherit_fixed_and_allow_unspecified(database):
    assert database._effective_parameters("grow", None) == POLICY["grow"]
    assert database._effective_parameters("grow", {"min_freq": 7, "symmetry_fixes": True}) == {
        **POLICY["grow"], "symmetry_fixes": True}
    assert database._effective_parameters("mutate", {"min_size": 2, "max_rel_size": 0.5}) == {
        "min_size": 2, "max_rel_size": 0.5, "replace_cycles": "partial_exo"}


def test_fixed_minimum_does_not_fix_unspecified_maximum():
    database = CReMDatabase(DB, SET, fixed_parameters={"grow": {"min_atoms": 3}})
    assert database._effective_parameters("grow", {"max_atoms": 5}) == {
        "min_atoms": 3, "max_atoms": 5}
    with pytest.raises(ConfigurationError, match="min_atoms cannot exceed max_atoms"):
        database._effective_parameters("grow", {})


@pytest.mark.parametrize("entry", ["query", "apply", "path"])
def test_conflicting_parameters_rejected_in_all_entry_points(database, entry):
    request = dict(operation="grow", radius=4, replace_ids=[0], parameters={"min_atoms": 1})
    with pytest.raises(ConfigurationError, match="fixed for this run"):
        if entry == "query":
            database.compatible_fragments(smiles="CCO", **request)
        elif entry == "apply":
            database.apply(smiles="CCO", fragment_row_id=1, **request)
        else:
            database.apply_path("CCO", [{**request, "fragment_row_id": 1}])


def test_generation_passes_fixed_values_to_upstream(database, monkeypatch):
    captured = {}

    def grow(mol, **kwargs):
        captured.update(kwargs)
        return iter(())

    monkeypatch.setattr("crem_agent.crem_adapter.crem.grow_mol", grow)
    list(database._generate(operation="grow", smiles="CC", radius=4, second_smiles=None,
                            replace_ids=[0], replace_ids_2=None, parameters={}, filter_func=None))
    assert {key: captured[key] for key in POLICY["grow"]} == POLICY["grow"]
    assert captured["db_name"] == str(DB.resolve())
    assert captured["set_names"] == SET and captured["radius"] == 4


def test_effective_parameters_are_recorded_in_product_provenance(database, monkeypatch):
    monkeypatch.setattr(database, "_radius_records", lambda *_: [{
        "fragment_id": 1, "fragment_smiles": "C[*:1]"}])
    monkeypatch.setattr(database, "_generate", lambda **_: iter([("CCCO", "reaction", 7)]))
    result = database.apply(operation="grow", smiles="CCO", radius=4,
                            fragment_row_id=1, replace_ids=[0])
    assert result["products"][0]["parameters"] == POLICY["grow"]


@pytest.mark.parametrize("policy", [POLICY, {"grow": {"min_atoms": [1, 2]}}])
def test_worker_receives_fixed_policy(policy, monkeypatch):
    request = {}

    class Pipe:
        def send(self, result):
            assert result["kind"] == "result"

        def close(self):
            pass

    class WorkerDatabase:
        def __init__(self, *args, **kwargs):
            request.update(kwargs)

        def _compatible_fragments_unbounded(self, **kwargs):
            return {}

    monkeypatch.setattr("crem_agent.crem_adapter.CReMDatabase", WorkerDatabase)
    monkeypatch.setattr("crem_agent.crem_adapter._set_address_space_limit", lambda _: False)
    _compatible_query_worker(Pipe(), {
        "path": str(DB), "fragment_set": SET, "radius_min": 4, "radius_max": 4,
        "memory_mb": 8192, "timeout_seconds": 360,
        "fixed_parameters": policy, "query": {},
    })
    assert request["fixed_parameters"] == policy


def test_service_restores_and_advertises_constraints_and_refuses_changed_policy(run_db):
    with connect(run_db) as conn:
        config = json.loads(conn.execute("SELECT config_json FROM run_metadata").fetchone()[0])
        config["crem_parameters"] = POLICY
        config.update(compatible_query_timeout_seconds=360.0, compatible_query_memory_mb=8192)
        conn.execute("UPDATE run_metadata SET radius_min=4,radius_max=4,config_json=?,protonation_config=?",
                     (json.dumps(config), canonical_json({"program": None, "kind": "none", "sha256": None})))
    service = AgentService.resume(run_db)
    assert service.inspect_run_state()["crem_constraints"] == {
        "selected_set": SET, "allowed_radii": [4], "seed_radius": 4,
        "fixed_parameters": POLICY,
    }
    assert service.crem._effective_parameters("grow", {}) == POLICY["grow"]
    expected = RunConfig(
        output_db=run_db, crem_db=DB, radius_min=4, radius_max=4,
        max_successful_dockings=3, max_dock_batch=2, crem_parameters=POLICY,
        session_rollover_every=1,
    )
    assert AgentService.resume(run_db, expected=expected).crem.fixed_parameters == POLICY
    with pytest.raises(ConfigurationError, match="restart configuration mismatch.*crem_parameters"):
        AgentService.resume(run_db, expected=replace(expected, crem_parameters={}))


def test_real_initialization_persists_constraints(tmp_path):
    config = RunConfig(output_db=tmp_path / "run.db", crem_db=DB,
                       radius_min=4, radius_max=4, crem_parameters=POLICY)
    result = initialize_run(config)
    assert result["crem_constraints"]["fixed_parameters"] == POLICY
    resumed = AgentService.resume(config.output_db, expected=config)
    assert resumed.crem._effective_parameters("grow", {}) == POLICY["grow"]
    with pytest.raises(ConfigurationError, match="fixed for this run"):
        resumed.crem._effective_parameters("grow", {"min_freq": 1})


@pytest.mark.parametrize("rule", [[], [1, "2"], [-1, 2], {"choices": []},
                                  {"choices": 3}, {"choices": [1], "other": 2}])
def test_invalid_choice_lists_fail_configuration(rule):
    with pytest.raises(ConfigurationError):
        CReMDatabase(DB, SET, fixed_parameters={"grow": {"min_atoms": rule}})


def test_singleton_choice_inherits_one_value():
    database = CReMDatabase(DB, SET, fixed_parameters={"grow": {"min_atoms": [1]}})
    assert database._effective_parameters("grow", {}) == {"min_atoms": 1}
    assert database._effective_parameters("grow", {"min_atoms": 1}) == {"min_atoms": 1}
    with pytest.raises(ConfigurationError, match="fixed for this run"):
        database._effective_parameters("grow", {"min_atoms": 2})


def test_boolean_and_string_choices_keep_upstream_parameter_types():
    database = CReMDatabase(DB, SET, fixed_parameters={"mutate": {
        "replace_cycles": [False, True, "partial_exo"], "symmetry_fixes": [True, False]}})
    assert database._effective_parameters("mutate", {
        "replace_cycles": True, "symmetry_fixes": False,
    }) == {"replace_cycles": True, "symmetry_fixes": False}


def test_multiple_choices_require_agent_decision_and_check_bounds():
    database = CReMDatabase(DB, SET, fixed_parameters={"grow": {
        "min_atoms": [2, 6], "max_atoms": {"choices": [3, 5]}}})
    with pytest.raises(ConfigurationError, match="choose one.*explicitly"):
        database._effective_parameters("grow", {})
    with pytest.raises(ConfigurationError, match="outside the allowed"):
        database._effective_parameters("grow", {"min_atoms": 1, "max_atoms": 3})
    with pytest.raises(ConfigurationError, match="cannot exceed"):
        database._effective_parameters("grow", {"min_atoms": 6, "max_atoms": 5})
    assert database._effective_parameters("grow", {"min_atoms": 2, "max_atoms": 5}) == {
        "min_atoms": 2, "max_atoms": 5}


@pytest.mark.parametrize("entry", ["query", "apply", "path"])
def test_allowed_choices_enforced_at_all_entry_points(entry):
    database = CReMDatabase(DB, SET, fixed_parameters={"grow": {"min_atoms": [1, 2]}})
    request = dict(operation="grow", radius=3, replace_ids=[0], parameters={"min_atoms": 3})
    with pytest.raises(ConfigurationError, match="outside the allowed"):
        if entry == "query":
            database.compatible_fragments(smiles="CCO", **request)
        elif entry == "apply":
            database.apply(smiles="CCO", fragment_row_id=1, **request)
        else:
            database.apply_path("CCO", [{**request, "fragment_row_id": 1}])


def test_selected_value_reaches_upstream_and_provenance(monkeypatch):
    database = CReMDatabase(DB, SET, fixed_parameters={"grow": {
        "min_atoms": [1, 2], "max_atoms": [4]}})
    captured = {}

    def grow(mol, **kwargs):
        captured.update(kwargs)
        return iter([("CCCO", "reaction", 10)])

    monkeypatch.setattr("crem_agent.crem_adapter.crem.grow_mol", grow)
    monkeypatch.setattr(database, "_radius_records", lambda *_: [{
        "fragment_id": 1, "fragment_smiles": "C[*:1]"}])
    result = database.apply(operation="grow", smiles="CCO", radius=3,
                            fragment_row_id=1, replace_ids=[0], parameters={"min_atoms": 2})
    assert captured["min_atoms"] == 2 and captured["max_atoms"] == 4
    assert result["products"][0]["parameters"] == {"min_atoms": 2, "max_atoms": 4}


def test_native_range_and_explicit_choices_for_native_parameter(monkeypatch):
    policy = {"link": {"dist": [2, 4]}, "make_cycle": {"ring_size": {"choices": [5, 6]}}}
    database = CReMDatabase(DB, SET, fixed_parameters=policy)
    assert database._effective_parameters("link", {}) == {"dist": [2, 4]}
    assert database._effective_parameters("make_cycle", {"ring_size": 6}) == {"ring_size": 6}
    captured = {}

    def link(*args, **kwargs):
        captured.update(kwargs)
        return iter(())

    monkeypatch.setattr("crem_agent.crem_adapter.crem.link_mols", link)
    list(database._generate(operation="link", smiles="CCO", radius=3, second_smiles="CCN",
                            replace_ids=[0], replace_ids_2=[0], parameters={}, filter_func=None))
    assert captured["dist"] == (2, 4)


def test_choice_policy_survives_resume(tmp_path):
    policy = {"grow": {"min_atoms": [1, 2], "max_atoms": [4]}}
    config = RunConfig(output_db=tmp_path / "run.db", crem_db=DB, crem_parameters=policy)
    initialize_run(config)
    service = AgentService.resume(config.output_db, expected=config)
    assert service.inspect_run_state()["crem_constraints"]["fixed_parameters"] == policy
    assert service.crem._effective_parameters("grow", {"min_atoms": 2}) == {
        "min_atoms": 2, "max_atoms": 4}
    with pytest.raises(ConfigurationError, match="restart configuration mismatch.*crem_parameters"):
        AgentService.resume(config.output_db, expected=replace(config, crem_parameters={}))


@pytest.mark.parametrize("rule", ["typo", ["no", "typo"], {"choices": [False, "typo"]}])
def test_invalid_replace_cycles_rejected_before_initialization(tmp_path, rule):
    config = RunConfig(output_db=tmp_path / "unused.db", crem_db=DB,
                       crem_parameters={"mutate": {"replace_cycles": rule}})
    with pytest.raises(ConfigurationError, match="replace_cycles must be one of"):
        initialize_run(config)
    assert not config.output_db.exists()


def test_property_filter_choices_and_ranges_reach_upstream(monkeypatch):
    database = CReMDatabase(DB, SET, fixed_parameters={"grow": {
        "mw": [100.0, 150.0], "logp": {"range": [-1.0, 3.0]},
    }})
    captured = {}

    def grow(mol, **kwargs):
        captured.update(kwargs)
        return iter(())

    monkeypatch.setattr("crem_agent.crem_adapter.crem.grow_mol", grow)
    list(database._generate(operation="grow", smiles="CCO", radius=3, second_smiles=None,
                            replace_ids=[0], replace_ids_2=None, parameters={"mw": 100.0}, filter_func=None))
    assert captured["mw"] == 100.0 and captured["logp"] == (-1.0, 3.0)
    with pytest.raises(ConfigurationError, match="outside the allowed"):
        database._effective_parameters("grow", {"mw": 200.0})


def test_real_crem_property_filter_query():
    database = CReMDatabase(DB, SET)
    result = database.compatible_fragments(
        operation="grow", smiles="CCO", radius=3, replace_ids=[0],
        parameters={"mw": {"range": [0, 1000]}, "rtb": 0}, limit=1,
    )
    assert result["fragments"]
    assert all(row["rtb"] == 0 and 0 <= row["mw"] <= 1000 for row in result["fragments"])


def test_unknown_property_gets_upstream_structured_feedback():
    database = CReMDatabase(DB, SET)
    with pytest.raises(ConfigurationError, match="Column no_such_property not found"):
        database.compatible_fragments(
            operation="grow", smiles="CCO", radius=3, replace_ids=[0],
            parameters={"no_such_property": 1}, limit=1,
        )


def test_non_signature_keywords_are_left_to_upstream_validation():
    database = CReMDatabase(DB, SET)
    assert database._effective_parameters("mutate", {"min_atoms": "not-a-column"}) == {
        "min_atoms": "not-a-column", "replace_cycles": "partial_exo"}


def test_mutate_cycle_default_is_passed_to_crem_and_recorded(monkeypatch):
    database = CReMDatabase(DB, SET)
    captured = {}

    def mutate(mol, **kwargs):
        captured.update(kwargs)
        return iter([("CCN", "reaction", 10)])

    monkeypatch.setattr("crem_agent.crem_adapter.crem.mutate_mol", mutate)
    monkeypatch.setattr(database, "_radius_records", lambda *_: [{
        "fragment_id": 1, "fragment_smiles": "N[*:1]"}])
    result = database.apply(operation="mutate", smiles="CCO", radius=3,
                            fragment_row_id=1, replace_ids=[2])
    assert captured["replace_cycles"] == "partial_exo"
    assert result["products"][0]["parameters"]["replace_cycles"] == "partial_exo"
    assert "replace_cycles" not in database._effective_parameters("grow", {})


def test_mutate_cycle_default_can_be_overridden_but_cannot_bypass_policy():
    database = CReMDatabase(DB, SET)
    assert database._effective_parameters("mutate", {"replace_cycles": "no"}) == {"replace_cycles": "no"}
    fixed = CReMDatabase(DB, SET, fixed_parameters={"mutate": {"replace_cycles": ["forced"]}})
    assert fixed._effective_parameters("mutate", {}) == {"replace_cycles": "forced"}
    choices = CReMDatabase(DB, SET, fixed_parameters={"mutate": {"replace_cycles": ["no", "forced"]}})
    with pytest.raises(ConfigurationError, match="choose one.*explicitly"):
        choices._effective_parameters("mutate", {})
    with pytest.raises(ConfigurationError, match="outside the allowed"):
        choices._effective_parameters("mutate", {"replace_cycles": "partial_exo"})


@pytest.mark.parametrize("error", [
    TypeError("upstream() got multiple values for keyword argument 'min_size'"),
    TypeError("upstream() got an unexpected keyword argument 'unknown'"),
    ValueError("Value for mw must be a single value or a tuple of two values"),
])
def test_upstream_parameter_errors_are_structured(error):
    from crem_agent.crem_adapter import _crem_products

    def products():
        raise error
        yield

    with pytest.raises(ConfigurationError, match="invalid CReM parameters"):
        list(_crem_products(products))


@pytest.mark.parametrize("error", [ValueError("unexpected internal defect"), TypeError("unexpected defect")])
def test_upstream_programming_errors_are_not_hidden(error):
    from crem_agent.crem_adapter import _crem_products

    def products():
        raise error
        yield

    with pytest.raises(type(error), match="unexpected") as caught:
        list(_crem_products(products))
    assert caught.value is error


@pytest.mark.parametrize("bounds", [[], [1], [3, 2], [1, "two"], [False, 2]])
def test_malformed_property_range_rejected(bounds):
    with pytest.raises(ConfigurationError, match="invalid type"):
        CReMDatabase(DB, SET, fixed_parameters={"grow": {"mw": {"range": bounds}}})
