import pytest

from crem_agent.chemistry import properties
from crem_agent.errors import (
    BudgetError,
    ChemistryError,
    ConfigurationError,
    DuplicateMoleculeError,
    StateError,
)
from crem_agent.repository import optimization_score, score_direction
from crem_agent.schema import connect
from crem_agent.service import AgentService
from crem_agent.tool_api import dispatch_tool
from conftest import add_candidate, add_seed, issue_candidate_token


def test_seed_parent_is_null(repo):
    add_seed(repo)
    assert repo.molecule("seed-01")["molecule"]["parent_id"] is None


def test_seed_parent_original_is_own_id(repo):
    add_seed(repo)
    assert repo.molecule("seed-01")["molecule"]["parent_original_id"] == "seed-01"


def test_successful_seed_does_not_increment_budget(repo):
    add_seed(repo)
    assert repo.generated_success_count() == 0


def test_generated_success_increments_budget(repo):
    add_seed(repo); repo.start_iteration(); mid = add_candidate(repo, 1, "CCCO")
    repo.set_docking_result(mid, {"docking_score": -6, "mol_block": "pose"})
    assert repo.generated_success_count() == 1


def test_generated_failure_does_not_increment_budget(repo):
    add_seed(repo); repo.start_iteration(); mid = add_candidate(repo, 1, "CCCO")
    repo.set_docking_result(mid, None, "bad ligand")
    assert repo.generated_success_count() == 0


def test_candidate_inserted_pending(repo):
    add_seed(repo); repo.start_iteration(); mid = add_candidate(repo, 1, "CCCO")
    assert repo.molecule(mid)["molecule"]["docking_status"] == "PENDING"


def test_success_changes_state(repo):
    add_seed(repo); repo.start_iteration(); mid = add_candidate(repo, 1, "CCCO")
    repo.set_docking_result(mid, {"docking_score": -6, "mol_block": "pose"})
    assert repo.molecule(mid)["molecule"]["docking_status"] == "SUCCESS"


def test_failure_changes_state_and_remains(repo):
    add_seed(repo); repo.start_iteration(); mid = add_candidate(repo, 1, "CCCO")
    repo.set_docking_result(mid, None, "invalid pose")
    row = repo.molecule(mid)["molecule"]
    assert (row["docking_status"], row["docking_error"]) == ("FAILED", "invalid pose")


def test_failed_not_pending_on_restart(repo):
    add_seed(repo); repo.start_iteration(); mid = add_candidate(repo, 1, "CCCO"); repo.set_docking_result(mid, None, "bad")
    assert repo.pending() == []


def test_transient_failure_keeps_same_pending_row(repo):
    add_seed(repo); repo.start_iteration(); mid = add_candidate(repo, 1, "CCCO")
    repo.set_docking_result(mid, None, "worker killed", transient=True)
    assert [x["id"] for x in repo.pending()] == [mid]
    with connect(repo.path, readonly=True) as c:
        assert c.execute("SELECT COUNT(*) FROM mols WHERE id=?", (mid,)).fetchone()[0] == 1


@pytest.mark.parametrize("status", ["SUCCESS", "FAILED", "seed"])
def test_duplicate_against_any_existing_row_rejected(repo, status):
    if status == "seed":
        add_seed(repo)
    else:
        add_seed(repo); repo.start_iteration(); mid = add_candidate(repo, 1, "CCCO")
        repo.set_docking_result(mid, {"docking_score": -6, "mol_block": "pose"} if status == "SUCCESS" else None, "bad")
    with pytest.raises(DuplicateMoleculeError):
        repo.insert_seed(mol_id="seed-02", smiles="CCO" if status == "seed" else "CCCO",
                         props=properties("CCO" if status == "seed" else "CCCO"), rank=2,
                         provenance="USER_INPUT", rationale="duplicate", metrics={})


def test_same_final_from_hypotheses_only_inserted_once(repo):
    add_seed(repo); repo.start_iteration(); add_candidate(repo, 1, "CCCO")
    with pytest.raises(DuplicateMoleculeError):
        add_candidate(repo, 1, "CCCO")


def test_single_step_genealogy(repo):
    add_seed(repo); repo.start_iteration(); mid = add_candidate(repo, 1, "CCCO")
    assert repo.molecule(mid)["molecule"]["parent_id"] == "seed-01"


def test_multistep_path_is_preserved_without_intermediate_rows(repo):
    add_seed(repo); repo.start_iteration()
    path = [
        {"operation": "grow", "radius": 3, "product_smiles": "CCCO"},
        {"operation": "mutate", "radius": 4, "product_smiles": "CCCN"},
    ]
    token = issue_candidate_token(repo, parent="seed-01", source_mol_ids=["seed-01"],
                                  path=path, final_smiles="CCCN")
    mid = repo._insert_candidate_action(iteration=1, hypothesis_id=None, primary_parent_id="seed-01",
        source_mol_ids=["seed-01"], final_smiles="CCCN", path=path,
        rationale="multi", expected_effect="test", deterministic_seed=2, candidate_token=token)
    assert "CCCO" in repo.molecule(mid)["action"]["transient_smiles_json"]
    assert "CCCO" not in repo.known_smiles()


def test_link_records_all_sources_and_primary_parent(repo):
    add_seed(repo); add_seed(repo, "seed-02", "CCN", -4); repo.start_iteration()
    path = [{"operation": "link", "radius": 3, "product_smiles": "CCOCCN"}]
    token = issue_candidate_token(repo, parent="seed-01", source_mol_ids=["seed-01", "seed-02"],
                                  path=path, final_smiles="CCOCCN")
    mid = repo._insert_candidate_action(iteration=1,hypothesis_id=None,primary_parent_id="seed-01",
        source_mol_ids=["seed-01","seed-02"],final_smiles="CCOCCN",path=path,
        rationale="link",expected_effect="test",deterministic_seed=3,candidate_token=token)
    item = repo.molecule(mid)
    assert item["molecule"]["parent_id"] == "seed-01"
    assert item["action"]["source_mol_ids_json"] == '["seed-01","seed-02"]'


@pytest.mark.parametrize(
    ("altered_field", "message"),
    [
        ("primary_parent_id", "primary parent mismatch"),
        ("source_mol_ids", "source molecule mismatch"),
        ("path", "transformation path mismatch"),
        ("final_smiles", "final molecule mismatch"),
    ],
)
def test_repository_rejects_candidate_data_not_authorized_by_token(repo, altered_field, message):
    add_seed(repo)
    add_seed(repo, "seed-02", "CCN", -4)
    repo.start_iteration()
    path = [{"operation": "grow", "radius": 3, "product_smiles": "CCCO"}]
    token = issue_candidate_token(repo, parent="seed-01", source_mol_ids=["seed-01"],
                                  path=path, final_smiles="CCCO")
    values = {
        "primary_parent_id": "seed-01",
        "source_mol_ids": ["seed-01"],
        "path": path,
        "final_smiles": "CCCO",
    }
    replacements = {
        "primary_parent_id": "seed-02",
        "source_mol_ids": ["seed-02"],
        "path": [{"operation": "mutate", "radius": 4, "product_smiles": "CCCO"}],
        "final_smiles": "CCCCO",
    }
    values[altered_field] = replacements[altered_field]

    with pytest.raises(StateError, match=message):
        repo._insert_candidate_action(
            iteration=1, hypothesis_id=None,
            rationale="tampered", expected_effect="none", deterministic_seed=4,
            candidate_token=token, **values,
        )
    with connect(repo.path, readonly=True) as conn:
        row = conn.execute("SELECT status FROM agent_candidate_tokens WHERE token=?", (token,)).fetchone()
        assert row[0] == "READY"
        assert conn.execute("SELECT COUNT(*) FROM mols WHERE iteration=1").fetchone()[0] == 0


def test_repository_rejects_unknown_and_consumed_candidate_tokens(repo):
    add_seed(repo)
    repo.start_iteration()
    path = [{"operation": "grow", "radius": 3, "product_smiles": "CCCO"}]
    arguments = dict(
        iteration=1, hypothesis_id=None, primary_parent_id="seed-01", source_mol_ids=["seed-01"],
        final_smiles="CCCO", path=path, rationale="authorized",
        expected_effect="test", deterministic_seed=5,
    )
    with pytest.raises(StateError, match="valid READY server token"):
        repo._insert_candidate_action(candidate_token="not-a-token", **arguments)

    token = issue_candidate_token(repo, parent="seed-01", source_mol_ids=["seed-01"],
                                  path=path, final_smiles="CCCO")
    repo._insert_candidate_action(candidate_token=token, **arguments)
    with pytest.raises(StateError, match="valid READY server token"):
        repo._insert_candidate_action(candidate_token=token, **arguments)


def test_repository_rejects_token_with_internally_inconsistent_final_product(repo):
    add_seed(repo)
    repo.start_iteration()
    path = [{"operation": "grow", "radius": 3, "product_smiles": "CCCO"}]
    token = issue_candidate_token(repo, parent="seed-01", source_mol_ids=["seed-01"],
                                  path=path, final_smiles="CCCN")
    with pytest.raises(StateError, match="path and assigned molecule disagree"):
        repo._insert_candidate_action(
            iteration=1, hypothesis_id=None, primary_parent_id="seed-01", source_mol_ids=["seed-01"],
            final_smiles="CCCN", path=path, rationale="malformed token",
            expected_effect="none", deterministic_seed=6, candidate_token=token,
        )


def test_repository_never_submits_unassigned_stereochemistry(repo):
    add_seed(repo); repo.start_iteration()
    path = [{"operation": "grow", "radius": 3, "product_smiles": "CC(F)Cl"}]
    token = issue_candidate_token(
        repo, parent="seed-01", source_mol_ids=["seed-01"], path=path,
        final_smiles="CC(F)Cl",
    )
    with pytest.raises(StateError, match="unassigned stereochemistry"):
        repo._insert_candidate_action(
            iteration=1, hypothesis_id=None, primary_parent_id="seed-01",
            source_mol_ids=["seed-01"], final_smiles="CC(F)Cl", path=path,
            rationale="invalid", expected_effect="none", deterministic_seed=1,
            candidate_token=token,
        )


def test_repository_cannot_use_token_to_bypass_final_filter(repo):
    add_seed(repo)
    repo.start_iteration()
    filtered_smiles = "C" * 40
    path = [{"operation": "grow", "radius": 3, "product_smiles": filtered_smiles}]
    token = issue_candidate_token(repo, parent="seed-01", source_mol_ids=["seed-01"],
                                  path=path, final_smiles=filtered_smiles)
    with pytest.raises(ChemistryError, match="hard physicochemical filter failed"):
        repo._insert_candidate_action(
            iteration=1, hypothesis_id=None, primary_parent_id="seed-01", source_mol_ids=["seed-01"],
            final_smiles=filtered_smiles, path=path, rationale="filter bypass",
            expected_effect="none", deterministic_seed=7, candidate_token=token,
        )
    with connect(repo.path, readonly=True) as conn:
        assert conn.execute(
            "SELECT status FROM agent_candidate_tokens WHERE token=?", (token,)
        ).fetchone()[0] == "READY"


def test_batch_shrinks_near_budget(repo):
    add_seed(repo); repo.start_iteration()
    for smi in ("CCCO", "CCCC"):
        mid = add_candidate(repo, 1, smi); repo.set_docking_result(mid, {"docking_score": -6, "mol_block": "pose"})
    assert repo.budget_status()["allowed_batch"] == 1


def test_batch_cannot_exceed_remaining_budget(repo):
    add_seed(repo); repo.start_iteration()
    add_candidate(repo, 1, "CCCO"); add_candidate(repo, 1, "CCCC")
    with pytest.raises(BudgetError):
        add_candidate(repo, 1, "CCN")


@pytest.mark.parametrize("backend,raw,expected", [("qvina", -7.5, 7.5), ("vina", -6, 6), ("gnina", .72, .72)])
def test_score_adapter_preserves_direction(backend, raw, expected):
    assert optimization_score(raw, backend) == expected


def test_raw_score_is_never_normalized_in_db(repo):
    add_seed(repo); repo.start_iteration(); mid = add_candidate(repo, 1, "CCCO")
    repo.set_docking_result(mid, {"docking_score": -7.25, "mol_block": "pose"})
    assert repo.molecule(mid)["molecule"]["docking_score"] == -7.25


def test_typed_molecule_summaries_exclude_structure_blocks(repo):
    add_seed(repo)
    repo.start_iteration()
    mid = add_candidate(repo, 1, "CCCO")
    repo.set_docking_result(mid, {
        "docking_score": -7.25,
        "mol_block": "MOL\n" * 1000,
        "raw_block": "PDBQT\n" * 1000,
    })

    full = repo.molecule(mid)["molecule"]
    inspected = repo.molecule_summary(mid)["molecule"]
    listed = repo.best_molecules(1, generated_only=True)[0]
    response = dispatch_tool(AgentService(repo.path), "inspect_molecule", {"mol_id": mid})
    dispatched = response["molecule"]

    assert full["mol_block"] and full["raw_block"]
    for item in (inspected, listed, dispatched):
        assert item["raw_pose_available"] is True
        assert item["mol_block_available"] is True
        assert not {"raw_block", "mol_block", "source_mol_block", "source_mol_block_input",
                    "source_mol_block_protonated", "smi_protonated"}.intersection(item)
    assert response["action"]["operation_summary"] == "grow"
    assert "transformation_path_json" not in response["action"]
    assert "transient_smiles_json" not in response["action"]


def test_persisted_direction_controls_ranking(repo):
    add_seed(repo); repo.start_iteration(); mid = add_candidate(repo, 1, "CCCO")
    repo.set_docking_result(mid, {"docking_score": -6, "mol_block": "pose"})
    with connect(repo.path) as c:
        c.execute("UPDATE run_metadata SET docking_score_direction='maximize' WHERE id=1")
    assert repo.best_molecules(1)[0]["id"] == "seed-01"


@pytest.mark.parametrize("limit", [0, -1, 501, True, 1.5, "10"])
def test_best_molecules_rejects_invalid_limit(repo, limit):
    with pytest.raises(ConfigurationError, match="limit"):
        repo.best_molecules(limit=limit)


@pytest.mark.parametrize("offset", [-1, True, 1.5, "1"])
def test_best_molecules_rejects_invalid_offset(repo, offset):
    with pytest.raises(ConfigurationError, match="offset"):
        repo.best_molecules(offset=offset)
