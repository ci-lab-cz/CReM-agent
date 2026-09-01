from pathlib import Path

import pytest

from crem_agent.crem_adapter import CReMDatabase, OPERATIONS
from crem_agent.errors import ChemistryError, ConfigurationError


@pytest.fixture(scope="module")
def cremdb():
    return CReMDatabase(Path(__file__).parents[1] / "v2.db", "chembl33_sa25_noalerts")


def test_schema_v2_and_selected_set_validated(cremdb):
    assert cremdb.inspect()["version"] == 2
    assert cremdb.inspect()["selected_set"] == "chembl33_sa25_noalerts"


@pytest.mark.parametrize("radius", [2, 6])
def test_radius_outside_three_to_five_rejected(cremdb, radius):
    with pytest.raises(ConfigurationError, match="no fallback"):
        cremdb._validate_radius(radius)


def test_all_pinned_dev_operations_exposed():
    assert OPERATIONS == ("mutate", "grow", "link", "make_cycle")


def test_missing_fragment_set_fails_early():
    with pytest.raises(ConfigurationError):
        CReMDatabase(Path(__file__).parents[1] / "v2.db", "not_a_set")


def test_seed_query_returns_valid_capped_structures(cremdb):
    rows = cremdb.seed_fragments(limit=12)
    assert len(rows) == 12
    assert all("*" not in row["capped_smiles"] for row in rows)
    assert {row["membership_radius"] for row in rows} == {3, 4, 5}


def test_fragment_inspection_is_selected_set_only(cremdb):
    row = cremdb.seed_fragments(limit=1)[0]
    detail = cremdb.inspect_fragment(row["fragment_id"], radius=3)
    assert all(x["frequency"] > 0 for x in detail["memberships"]["3"])
    assert isinstance(detail["memberships"]["3_truncated"], bool)
    assert detail["memberships"]["3_returned"] == len(detail["memberships"]["3"])


def test_inspect_atoms_returns_stable_topology_without_selecting_sites(cremdb):
    result = cremdb.inspect_atoms("CCO")
    assert [atom["atom_id"] for atom in result["atoms"]] == [0, 1, 2]
    assert result["atoms"][0]["neighbors"] == [1]
    assert result["atoms"][2]["total_hydrogens"] == 1
    assert {(bond["begin_atom_id"], bond["end_atom_id"]) for bond in result["bonds"]} == {(0, 1), (1, 2)}
    assert result["input_smiles"] == "CCO" and "input_smiles" in result["atom_id_basis"]


@pytest.mark.parametrize("operation,second", [("grow", None), ("mutate", None),
                                                ("make_cycle", None), ("link", "CCN")])
def test_fragment_queries_require_agent_selected_sites(cremdb, operation, second):
    with pytest.raises(ConfigurationError, match="agent-selected"):
        cremdb.compatible_fragments(operation=operation, smiles="CCO", second_smiles=second, radius=3)


def test_link_requires_agent_selected_site_on_both_molecules(cremdb):
    with pytest.raises(ConfigurationError, match="replace_ids_2"):
        cremdb.compatible_fragments(operation="link", smiles="CCO", second_smiles="CCN",
                                    radius=3, replace_ids=[0])


def test_inspect_reports_every_allowed_radius(cremdb):
    assert cremdb.inspect()["allowed_radii"] == [3, 4, 5]


def test_multistep_intermediate_may_violate_limits(monkeypatch, cremdb):
    products = iter([
        {"products": [{"product_smiles": "C" * 40, "operation": "grow", "radius": 3}],
         "truncated": False, "offset": 0},
        {"products": [{"product_smiles": "CCO", "operation": "mutate", "radius": 3}],
         "truncated": False, "offset": 0},
    ])
    monkeypatch.setattr(cremdb, "apply", lambda **kwargs: next(products))
    path = cremdb.apply_path("CC", [
        {"operation": "grow", "radius": 3, "fragment_row_id": 1},
        {"operation": "mutate", "radius": 3, "fragment_row_id": 2},
    ])
    assert path[-1]["product_smiles"] == "CCO"
    assert [step["enumerated_products"] for step in path] == [1, 1]


def test_multistep_cycle_is_rejected(monkeypatch, cremdb):
    monkeypatch.setattr(cremdb, "apply", lambda **kwargs: {
        "products": [{"product_smiles": "CC", "operation": "mutate", "radius": 3}],
        "truncated": False, "offset": 0,
    })
    with pytest.raises(ChemistryError, match="cycle"):
        cremdb.apply_path("CC", [{"operation": "mutate", "radius": 3, "fragment_row_id": 1}])


def test_crem_db_hash_unchanged_by_read_queries(cremdb):
    import hashlib
    path = cremdb.path
    before = (path.stat().st_size, path.stat().st_mtime_ns)
    cremdb.inspect(); cremdb.seed_fragments(limit=1)
    assert (path.stat().st_size, path.stat().st_mtime_ns) == before


def test_exact_compatible_fragment_row_can_be_applied(cremdb):
    query = cremdb.compatible_fragments(
        operation="grow", smiles="CCO", radius=3, replace_ids=[0],
        parameters={"min_atoms": 1, "max_atoms": 2}, limit=1,
    )
    row = query["fragments"][0]
    result = cremdb.apply(
        operation="grow", smiles="CCO", radius=3, replace_ids=[0],
        fragment_row_id=row["fragment_row_id"], parameters={"min_atoms": 1, "max_atoms": 2},
    )
    assert result["products"]
    assert all(item["fragment_row_id"] == row["fragment_row_id"] for item in result["products"])


def test_apply_reports_product_truncation_and_paging(monkeypatch, cremdb):
    monkeypatch.setattr(cremdb, "_generate", lambda **kwargs: iter([
        ["CCC", "r1", 1], ["CCCC", "r2", 1], ["CCCCC", "r3", 1],
    ]))
    monkeypatch.setattr(cremdb, "_radius_records", lambda radius, ids: [
        {"fragment_id": 1, "fragment_smiles": "[*:1]C"}
    ])
    first = cremdb.apply(operation="grow", smiles="CC", radius=3, fragment_row_id=1, replace_ids=[0],
                         max_products=2)
    assert first["truncated"] and first["next_offset"] == 2
    assert [x["product_smiles"] for x in first["products"]] == ["CCC", "CCCC"]
    second = cremdb.apply(operation="grow", smiles="CC", radius=3, fragment_row_id=1, replace_ids=[0],
                          max_products=2, offset=2)
    assert not second["truncated"] and [x["product_smiles"] for x in second["products"]] == ["CCCCC"]


def test_multistep_requires_agent_choice_when_operation_has_multiple_products(monkeypatch, cremdb):
    monkeypatch.setattr(cremdb, "apply", lambda **kwargs: {
        "products": [{"product_smiles": "CCC"}, {"product_smiles": "CCCC"}],
        "truncated": False, "offset": 0,
    })
    with pytest.raises(ConfigurationError, match="agent must specify product_index"):
        cremdb.apply_path("CC", [{"operation": "grow", "radius": 3, "fragment_row_id": 1}])
    path = cremdb.apply_path("CC", [{"operation": "grow", "radius": 3,
                                      "fragment_row_id": 1, "product_index": 1}])
    assert path[-1]["product_smiles"] == "CCCC"


def test_truncated_single_product_page_still_requires_explicit_agent_choice(monkeypatch, cremdb):
    monkeypatch.setattr(cremdb, "apply", lambda **kwargs: {
        "products": [{"product_smiles": "CCC"}], "truncated": True, "offset": 0,
    })
    step = {"operation": "grow", "radius": 3, "fragment_row_id": 1, "max_products": 1}
    with pytest.raises(ConfigurationError, match="agent must specify product_index"):
        cremdb.apply_path("CC", [step])
    assert cremdb.apply_path("CC", [{**step, "product_index": 0}])[-1]["product_smiles"] == "CCC"


def test_each_path_step_requires_agent_choice_for_unassigned_stereo(monkeypatch, cremdb):
    monkeypatch.setattr(cremdb, "apply", lambda **kwargs: {
        "products": [{"product_smiles": "CC(F)Cl"}], "truncated": False, "offset": 0,
    })
    step = {"operation": "grow", "radius": 3, "fragment_row_id": 1}
    with pytest.raises(ChemistryError, match="agent-selected"):
        cremdb.apply_path("CC", [step])
    selected = "C[C@H](F)Cl"
    path = cremdb.apply_path("CC", [{**step, "stereoisomer_smiles": selected}])
    assert path[-1]["product_smiles"] == selected
    assert path[-1]["crem_product_smiles"] == "CC(F)Cl"
