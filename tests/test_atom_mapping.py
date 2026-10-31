import gzip
import hashlib
import json
from types import SimpleNamespace

import pytest
from rdkit import Chem

from crem_agent.analysis import (
    analyze_interactions,
    compact_interaction_result,
    get_pose_atoms,
    inspect_pose,
    ligand_atom_mapping,
    ligand_atom_mapping_with_preparation,
)
from crem_agent.crem_adapter import CReMDatabase
from crem_agent.errors import ConfigurationError, StateError
from crem_agent.schema import connect
from crem_agent.service import AgentService
from crem_agent.util import canonical_json, utcnow


def _meeko_smiles_index_pairs(pdbqt: str) -> list[tuple[int, int]]:
    values = []
    for line in pdbqt.splitlines():
        if line.startswith("REMARK SMILES IDX "):
            values.extend(map(int, line.split()[3:]))
    assert len(values) % 2 == 0
    return list(zip(values[::2], values[1::2]))


def _stored_pose(repo, smiles="CCO"):
    mol = Chem.AddHs(Chem.MolFromSmiles(smiles))
    conformer = Chem.Conformer(mol.GetNumAtoms())
    for atom_id in range(mol.GetNumAtoms()):
        conformer.SetAtomPosition(atom_id, (float(atom_id), 0.0, 0.0))
    conformer.Set3D(True)
    mol.AddConformer(conformer)
    mol_block = Chem.MolToMolBlock(mol)
    repo.insert_seed(
        mol_id="pose-01", smiles=smiles, props=SimpleNamespace(
            mw=1.0, rtb=0, logp=0.0, tpsa=0.0, qed=0.0, scaffold="", fcsp3_bm=0.0,
        ), rank=1, provenance="USER_INPUT", rationale="pose fixture", metrics={},
    )
    repo.set_docking_result(
        "pose-01", {"docking_score": -7.25, "mol_block": mol_block, "raw_block": "POSE"}
    )
    return mol


def _pdb_atom(serial, name, residue, chain, residue_number, x, y, z, element):
    return (
        f"ATOM  {serial:5d} {name:>4s} {residue:>3s} {chain:1s}{residue_number:4d}    "
        f"{x:8.3f}{y:8.3f}{z:8.3f}  1.00 20.00          {element:>2s}\n"
    )


def test_reordered_pose_maps_to_parent_indices():
    smiles = "CC(O)C#N"
    parent = Chem.MolFromSmiles(smiles)
    order = list(reversed(range(parent.GetNumAtoms())))
    pose = Chem.RenumberAtoms(parent, order)
    result = ligand_atom_mapping(smiles, pose, Chem.MolToMolBlock(pose))
    assert result["status"] == "exact"
    assert [(a["crem_atom_id"], a["pose_atom_id"]) for a in result["atoms"]] == [
        (i, order.index(i)) for i in range(parent.GetNumAtoms())
    ]
    inspected = CReMDatabase.inspect_atoms(None, smiles)
    assert [(a["crem_atom_id"], a["element"]) for a in result["atoms"]] == [
        (a["atom_id"], a["element"]) for a in inspected["atoms"]
    ]


def test_symmetric_mapping_is_not_arbitrarily_selected():
    pose = Chem.MolFromSmiles("c1ccccc1")
    result = ligand_atom_mapping("c1ccccc1", pose, "pose")
    assert result["status"] == "unavailable"
    assert result["reason"] == "ambiguous atom correspondence"
    assert result["atoms"] == []


def test_meeko_smiles_order_resolves_symmetric_parent():
    smiles = "Oc1ccccc1"
    parent = Chem.MolFromSmiles(smiles)
    pose_smiles = Chem.MolToSmiles(parent, canonical=True, isomericSmiles=True)
    order = json.loads(parent.GetProp("_smilesAtomOutputOrder").replace(",]", "]"))
    pose = Chem.MolFromSmiles(pose_smiles)
    result = ligand_atom_mapping_with_preparation(
        smiles, pose, Chem.MolToMolBlock(pose), f"REMARK SMILES {pose_smiles}\nMODEL 1\nENDMDL\n")
    assert result["status"] == "exact"
    assert result["method"] == "validated_meeko_smiles_output_order"
    assert [(atom["pose_atom_id"], atom["crem_atom_id"]) for atom in result["atoms"]] == sorted(
        enumerate(order), key=lambda item: item[1])


def test_meeko_mapping_rejects_unrelated_or_reordered_pose():
    smiles = "Oc1ccccc1"
    parent = Chem.MolFromSmiles(smiles)
    pose_smiles = Chem.MolToSmiles(parent)
    pose = Chem.RenumberAtoms(Chem.MolFromSmiles(pose_smiles), list(reversed(range(parent.GetNumAtoms()))))
    result = ligand_atom_mapping_with_preparation(
        smiles, pose, Chem.MolToMolBlock(pose), f"REMARK SMILES {pose_smiles}\n")
    assert result["status"] == "unavailable"
    assert result["reason"] == "ambiguous atom correspondence"


def test_meeko_mapping_rejects_prepared_connectivity_change():
    pose = Chem.MolFromSmiles("c1ccccc1")
    result = ligand_atom_mapping_with_preparation(
        "Oc1ccccc1", pose, Chem.MolToMolBlock(pose), "REMARK SMILES c1ccccc1\n")
    assert result["status"] == "unavailable"


def test_meeko_mapping_allows_only_index_preserving_protonation_change():
    smiles = "NCC(=O)O"
    parent = Chem.MolFromSmiles(smiles)
    Chem.MolToSmiles(parent, canonical=True, isomericSmiles=True)
    output_order = json.loads(parent.GetProp("_smilesAtomOutputOrder").replace(",]", "]"))
    prepared_smiles = "[NH3+]CC(=O)[O-]"
    prepared = Chem.MolFromSmiles(prepared_smiles)
    assert [a.GetSymbol() for a in prepared.GetAtoms()] == [
        parent.GetAtomWithIdx(i).GetSymbol() for i in output_order
    ]
    result = ligand_atom_mapping_with_preparation(
        smiles, prepared, Chem.MolToMolBlock(prepared), f"REMARK SMILES {prepared_smiles}\n")
    assert result["status"] == "exact"
    assert result["method"] == "validated_meeko_smiles_output_order_with_protonation"
    assert result["prepared_smiles"] == prepared_smiles
    assert [a["crem_atom_id"] for a in result["atoms"]] == sorted(output_order)


def test_meeko_mapping_handles_protonation_that_reorders_atoms():
    smiles = "NC"
    prepared_smiles = "[NH3+]C"
    pose = Chem.MolFromSmiles(prepared_smiles)
    result = ligand_atom_mapping_with_preparation(
        smiles, pose, Chem.MolToMolBlock(pose), f"REMARK SMILES {prepared_smiles}\n")
    assert result["status"] == "exact"
    assert result["method"] == "validated_meeko_graph_isomorphism_with_protonation"
    assert [(a["crem_atom_id"], a["pose_atom_id"]) for a in result["atoms"]] == [(0, 0), (1, 1)]
    inspected = CReMDatabase.inspect_atoms(None, smiles)
    assert [(a["crem_atom_id"], a["element"]) for a in result["atoms"]] == [
        (a["atom_id"], a["element"]) for a in inspected["atoms"]]


def test_meeko_mapping_uses_one_complete_symmetric_isomorphism():
    smiles = "NC(C)C"
    prepared_smiles = "[NH3+]C(C)C"
    pose = Chem.MolFromSmiles(prepared_smiles)
    result = ligand_atom_mapping_with_preparation(
        smiles, pose, Chem.MolToMolBlock(pose), f"REMARK SMILES {prepared_smiles}\n")
    assert result["status"] == "symmetry_equivalent"
    assert result["equivalent_mapping_count"] == 2
    assert sorted(a["crem_atom_id"] for a in result["atoms"]) == list(range(4))
    assert sorted(a["pose_atom_id"] for a in result["atoms"]) == list(range(4))
    inspected = CReMDatabase.inspect_atoms(None, smiles)
    assert [(a["crem_atom_id"], a["element"]) for a in result["atoms"]] == [
        (a["atom_id"], a["element"]) for a in inspected["atoms"]]


def test_meeko_smiles_index_remark_is_not_parsed_as_smiles():
    smiles = "CC"
    pose = Chem.MolFromSmiles(smiles)
    result = ligand_atom_mapping_with_preparation(
        smiles, pose, Chem.MolToMolBlock(pose),
        "REMARK SMILES IDX 1 1 2 2\nREMARK SMILES CC\n")
    assert result["status"] in {"exact", "symmetry_equivalent"}
    assert result["prepared_smiles"] == "CC"


def test_easydock_meeko_conversion_preserves_smiles_index_coordinates():
    preparation = pytest.importorskip("easydock.dock.preparation_for_docking")
    smiles = "CC(O)C#N"
    template = Chem.MolFromSmiles(smiles)
    template.SetProp("_Name", "mapping-fixture")
    blocks = preparation.ligand_preparation(template, seed=43)
    assert blocks and len(blocks) == 1

    # Give every PDBQT serial a distinctive coordinate so a swapped symmetric
    # or hydrogen-interleaved atom cannot accidentally satisfy this test.
    pdbqt_lines = []
    expected_by_serial = {}
    for line in blocks[0].splitlines():
        if line.startswith(("ATOM", "HETATM")):
            serial = int(line[6:11])
            coordinates = (10.0 + serial, 20.0 + serial, 30.0 + serial)
            expected_by_serial[serial] = coordinates
            line = line[:30] + "".join(f"{value:8.3f}" for value in coordinates) + line[54:]
        pdbqt_lines.append(line)
    pdbqt = "\n".join(pdbqt_lines) + "\n"

    pairs = _meeko_smiles_index_pairs(pdbqt)
    assert sorted(smiles_idx for smiles_idx, _ in pairs) == list(range(1, template.GetNumAtoms() + 1))
    mol_block = preparation.pdbqt2molblock(pdbqt, template, "mapping-fixture")
    assert mol_block is not None
    pose = Chem.MolFromMolBlock(mol_block, removeHs=False)
    assert pose is not None
    conformer = pose.GetConformer()
    for smiles_idx, pdbqt_serial in pairs:
        assert tuple(conformer.GetAtomPosition(smiles_idx - 1)) == pytest.approx(
            expected_by_serial[pdbqt_serial], abs=1e-4)

    result = ligand_atom_mapping_with_preparation(smiles, pose, mol_block, pdbqt)
    assert result["status"] == "exact"
    serial_by_pose_idx = {smiles_idx - 1: serial for smiles_idx, serial in pairs}
    for atom in result["atoms"]:
        assert atom["coordinates_angstrom"] == pytest.approx(
            expected_by_serial[serial_by_pose_idx[atom["pose_atom_id"]]], abs=1e-4)


def test_added_hydrogens_do_not_get_parent_ids():
    pose = Chem.AddHs(Chem.MolFromSmiles("CCO"))
    result = ligand_atom_mapping("CCO", pose, "pose")
    assert result["status"] == "exact"
    assert len(result["atoms"]) == 3
    assert all(a["element"] != "H" for a in result["atoms"])
    assert [a["total_hydrogens"] for a in result["atoms"]] == [3, 2, 1]


def test_isotope_labelled_hydrogen_is_not_silently_removed():
    result = ligand_atom_mapping("[2H]CO", Chem.MolFromSmiles("CO"), "pose")
    assert result["status"] == "unavailable"
    assert result["reason"] == "isotope-labelled hydrogens cannot be mapped safely"
    assert result["atoms"] == []


def test_inspect_pose_is_summary_first_with_closest_contact(repo, tmp_path):
    mol = _stored_pose(repo)
    protein = tmp_path / "protein_h.pdb"
    protein.write_text(
        _pdb_atom(17, "NZ", "LYS", "A", 42, 0.0, 0.0, 2.0, "N")
        + _pdb_atom(18, "CA", "GLY", "B", 9, 20.0, 0.0, 0.0, "C")
    )
    with connect(repo.path) as conn:
        conn.execute(
            """INSERT INTO agent_analyses(
                   mol_id,analysis_type,parameters_json,result_json,created_at
               ) VALUES (?,'PROLIF',?,?,?)""",
            ("pose-01", canonical_json({}), canonical_json({}), utcnow()),
        )
        analysis_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    result = inspect_pose(
        repo, "pose-01", protein=protein, protein_logical_name="protein_h.pdb",
        score_direction="minimize",
    )

    assert result["smiles"] == "CCO"
    assert result["docking_score"] == -7.25
    assert result["score_direction"] == "minimize"
    assert result["atom_counts"] == {"total": mol.GetNumAtoms(), "heavy": 3}
    assert result["conformer_available"] is True
    assert result["has_3d"] is True
    assert result["geometry"]["centroid_angstrom"] == pytest.approx([1.0, 0.0, 0.0])
    assert result["geometry"]["bounding_box_angstrom"]["dimensions"] == [2.0, 0.0, 0.0]
    assert result["crem_atom_mapping"]["status"] == "exact"
    assert "atoms" not in result["crem_atom_mapping"]
    assert "atoms" not in result
    assert "mol_block" not in result
    assert "raw_block" not in result
    assert "coordinates_angstrom" not in result
    assert result["closest_protein_contact"]["protein_atom_id"] == 17
    assert result["closest_protein_contact"]["protein_atom_name"] == "NZ"
    assert result["closest_protein_contact"]["protein_residue"] == {
        "name": "LYS", "number": 42, "chain": "A", "insertion_code": None,
    }
    assert result["closest_protein_contact"]["distance_angstrom"] == 2.0
    assert result["detail_available"] == {
        "pose_atoms": True, "mol_block": True, "raw_pose_block": True,
    }
    assert result["prolif_analysis_ids"] == [analysis_id]
    assert result["prolif_analysis_count"] == 1
    assert result["prolif_analysis_ids_truncated"] is False


def test_get_pose_atoms_is_mapped_and_paginated(repo, tmp_path):
    mol = _stored_pose(repo)
    protein = tmp_path / "protein_h.pdb"
    protein.write_text(_pdb_atom(5, "OD1", "ASP", "C", 7, 1.0, 3.0, 0.0, "O"))

    first = get_pose_atoms(
        repo, "pose-01", protein=protein, protein_logical_name="protein_h.pdb",
        limit=2,
    )
    second = get_pose_atoms(
        repo, "pose-01", protein=protein, protein_logical_name="protein_h.pdb",
        offset=first["next_offset"], limit=100,
    )
    repeated_first = get_pose_atoms(
        repo, "pose-01", protein=protein, protein_logical_name="protein_h.pdb",
        limit=2,
    )

    assert repeated_first == first
    assert first["returned"] == 2
    assert first["has_more"] is True
    assert first["next_offset"] == 2
    assert [atom["pose_atom_id"] for atom in first["atoms"] + second["atoms"]] == list(
        range(mol.GetNumAtoms())
    )
    assert first["atoms"][0]["crem_atom_id"] == 0
    assert first["atoms"][0]["parent"]["element"] == "C"
    assert second["atoms"][-1]["element"] == "H"
    assert second["atoms"][-1]["crem_atom_id"] is None
    assert second["atoms"][-1]["parent"] is None
    assert first["atoms"][1]["closest_protein_contact"]["protein_residue"]["name"] == "ASP"
    assert first["atoms"][1]["closest_protein_contact"]["protein_atom_id"] == 5
    assert len(canonical_json(first).encode()) <= 32 * 1024
    assert len(canonical_json(second).encode()) <= 32 * 1024


def test_get_pose_atoms_enforces_response_byte_ceiling(repo, monkeypatch):
    mol = _stored_pose(repo)
    monkeypatch.setattr("crem_agent.analysis._POSE_RESPONSE_MAX_BYTES", 1024)

    page = get_pose_atoms(repo, "pose-01", limit=100)

    assert 0 < page["returned"] < mol.GetNumAtoms()
    assert page["has_more"] is True
    assert page["next_offset"] == page["returned"]
    assert len(canonical_json(page).encode()) <= 1024


def test_inspect_pose_bounds_associated_prolif_ids(repo):
    _stored_pose(repo)
    with connect(repo.path) as conn:
        conn.executemany(
            """INSERT INTO agent_analyses(
                   mol_id,analysis_type,parameters_json,result_json,created_at
               ) VALUES (?,'PROLIF',?,?,?)""",
            [("pose-01", "{}", "{}", utcnow()) for _ in range(101)],
        )

    result = inspect_pose(repo, "pose-01")

    assert result["prolif_analysis_count"] == 101
    assert len(result["prolif_analysis_ids"]) == 100
    assert result["prolif_analysis_ids"] == list(range(2, 102))
    assert result["prolif_analysis_ids_truncated"] is True


@pytest.mark.parametrize("kwargs", [
    {"limit": 0}, {"limit": 101}, {"limit": True}, {"offset": -1}, {"offset": True},
])
def test_get_pose_atoms_rejects_invalid_page(repo, kwargs):
    _stored_pose(repo)
    with pytest.raises(ConfigurationError):
        get_pose_atoms(repo, "pose-01", **kwargs)


def test_chemistry_and_stereo_mismatches_are_unavailable():
    for parent, pose in [("CCO", "CCN"), ("CCN", "CC[NH3+]"),
                         ("C[C@H](O)F", "C[C@@H](O)F"), ("CCO", "CCCO")]:
        result = ligand_atom_mapping(parent, Chem.MolFromSmiles(pose), "pose")
        assert result["status"] == "unavailable"
        assert result["atoms"] == []


def test_prolif_translates_parent_indices_not_residue_indices(monkeypatch, tmp_path):
    import prolif
    smiles = "CCO"
    pose = Chem.RenumberAtoms(Chem.AddHs(Chem.MolFromSmiles(smiles)), [2, 1, 0, 3, 4, 5, 6, 7, 8])
    block = Chem.MolToMolBlock(pose)
    repo = SimpleNamespace(molecule=lambda _: {"molecule": {
        "smi": smiles, "mol_block": block, "raw_block": None,
    }})
    monkeypatch.setattr(Chem, "MolFromPDBFile", lambda *a, **kw: Chem.MolFromSmiles("N"))
    occurrence = {
        "indices": {"ligand": (2,)},
        "parent_indices": {"ligand": (0, 8), "protein": (0,)},
    }
    monkeypatch.setattr(prolif, "Fingerprint", lambda **kw: SimpleNamespace(
        generate=lambda *a, **kw: {("LIG1", "RES1"): {"HBAcceptor": (occurrence,)}}))
    result = analyze_interactions(repo, "1", tmp_path / "protein.pdb")
    assert result["interactions"][0]["crem_atom_ids"] == [2, None]
    assert result["interactions"][0]["ligand_pose_atom_ids"] == [0, 8]
    assert result["interactions"][0]["metadata"]["indices"]["ligand"] == [2]
    assert len(result["crem_atom_mapping"]["atoms"]) == 3
    assert [(atom["pose_atom_id"], atom["element"], atom["crem_atom_id"])
            for atom in result["relevant_ligand_atoms"]] == [(0, "O", 2), (8, "H", None)]
    assert result["relevant_protein_atoms"] == [{
        "protein_atom_id": 0, "element": "N", "atomic_number": 7,
        "formal_charge": 0, "aromatic": False, "hybridization": "SP3",
    }]


def test_compact_prolif_result_handles_no_interactions():
    summary, archive = compact_interaction_result({
        "mol_id": "empty-01", "smiles": "CCO",
        "prolif_version": "test", "prolif_provenance": None,
        "crem_atom_mapping": {"status": "unavailable", "atoms": []},
        "relevant_ligand_atoms": [], "relevant_protein_atoms": [],
        "interactions": [],
    })
    assert summary["total_occurrence_count"] == 0
    assert summary["unique_interacting_residue_count"] == 0
    assert summary["counts_by_interaction_type"] == {}
    assert archive["occurrences"] == []


def test_service_compacts_and_pages_one_persisted_prolif_result(monkeypatch, repo, tmp_path):
    _stored_pose(repo)
    protein = tmp_path / "protein_h.pdb"
    protein.write_text("MODEL\nENDMDL\n")
    calculated = {
        "mol_id": "pose-01",
        "smiles": "CCO",
        "prolif_version": "test-version",
        "prolif_provenance": {"version": "test-version", "source": "fixture"},
        "crem_atom_mapping": {
            "status": "exact",
            "atoms": [
                {"pose_atom_id": 0, "crem_atom_id": 0, "element": "C"},
                {"pose_atom_id": 1, "crem_atom_id": 1, "element": "C"},
                {"pose_atom_id": 2, "crem_atom_id": 2, "element": "O"},
            ],
        },
        "relevant_ligand_atoms": [
            {"pose_atom_id": 1, "crem_atom_id": 1, "element": "C"},
            {"pose_atom_id": 2, "crem_atom_id": 2, "element": "O"},
        ],
        "relevant_protein_atoms": [
            {"protein_atom_id": 10, "element": "N", "pdb": {"atom_name": "ND1"}},
        ],
        "interactions": [
            {"ligand_residue": "LIG1", "protein_residue": "TYR20.A",
             "interaction": "Hydrophobic", "metadata": {"distance": 3.7},
             "ligand_pose_atom_ids": [1], "protein_atom_ids": [10],
             "crem_atom_ids": [1]},
            {"ligand_residue": "LIG1", "protein_residue": "ASP10.A",
             "interaction": "HBAcceptor", "metadata": {"distance": 2.8},
             "ligand_pose_atom_ids": [2], "protein_atom_ids": [10],
             "crem_atom_ids": [2]},
            {"ligand_residue": "LIG1", "protein_residue": "ASP10.A",
             "interaction": "HBAcceptor", "metadata": {"distance": 3.0},
             "ligand_pose_atom_ids": [2], "protein_atom_ids": [10],
             "crem_atom_ids": [2]},
        ],
    }
    calculation_calls = []
    monkeypatch.setattr("crem_agent.service.calculate_interactions", lambda *args, **kwargs: (
        calculation_calls.append((args, kwargs)) or calculated
    ))
    service = AgentService(repo.path)
    result = service.analyze_interactions(
        "pose-01", protein, receptor_logical_name="protein_h.pdb",
    )

    assert result["mapping_status"] == "exact"
    assert result["mapped_heavy_atom_count"] == 3
    assert result["total_occurrence_count"] == 3
    assert result["unique_interacting_residue_count"] == 2
    assert result["counts_by_interaction_type"] == {"HBAcceptor": 2, "Hydrophobic": 1}
    assert "interactions" not in result
    assert "crem_atom_mapping" not in result
    assert "top_residues" not in result
    assert result["detail_retrieval"]["parameters"]["analysis_id"] == result["analysis_id"]
    assert result["detail_retrieval"]["views"] == [
        "residues", "occurrences", "ligand_atoms", "protein_atoms",
    ]
    assert result["cache_hit"] is False
    assert len(calculation_calls) == 1

    cached = service.analyze_interactions(
        "pose-01", protein, receptor_logical_name="protein_h.pdb",
    )
    assert cached["analysis_id"] == result["analysis_id"]
    assert cached["cache_hit"] is True
    assert len(calculation_calls) == 1

    protein.write_text("MODEL changed\nENDMDL\n")
    changed_input = service.analyze_interactions(
        "pose-01", protein, receptor_logical_name="protein_h.pdb",
    )
    assert changed_input["analysis_id"] != result["analysis_id"]
    assert changed_input["cache_hit"] is False
    assert len(calculation_calls) == 2
    protein.write_text("MODEL\nENDMDL\n")
    assert service.analyze_interactions(
        "pose-01", protein, receptor_logical_name="protein_h.pdb",
    )["analysis_id"] == result["analysis_id"]
    assert len(calculation_calls) == 2

    with connect(repo.path, readonly=True) as conn:
        analysis = conn.execute(
            "SELECT * FROM agent_analyses WHERE analysis_id=?", (result["analysis_id"],)
        ).fetchone()
        artifact_id = json.loads(analysis["artifact_ids_json"])[0]
        artifact = conn.execute(
            "SELECT * FROM agent_artifacts WHERE artifact_id=?", (artifact_id,)
        ).fetchone()
    persisted_summary = json.loads(analysis["result_json"])
    assert persisted_summary["detail_retrieval"]["parameters"]["analysis_id"] == result["analysis_id"]
    parameters = json.loads(analysis["parameters_json"])
    assert parameters["receptor"] == "protein_h.pdb"
    assert parameters["receptor_sha256"] == hashlib.sha256(protein.read_bytes()).hexdigest()
    artifact_path = repo.path.parent / artifact["relative_path"]
    compressed = artifact_path.read_bytes()
    assert hashlib.sha256(compressed).hexdigest() == artifact["sha256"]
    archived = json.loads(gzip.decompress(compressed))
    assert archived["analysis_id"] == result["analysis_id"]
    assert archived["smiles"] == "CCO"
    assert archived["pose_hashes"]["mol_block_sha256"] == parameters[
        "cache_descriptor"
    ]["mol_block_sha256"]
    assert archived["prolif_provenance"] == calculated["prolif_provenance"]
    assert len(archived["occurrences"]) == 3
    assert archived["crem_atom_mapping"]["atoms"][2]["crem_atom_id"] == 2
    assert archived["relevant_ligand_atoms"] == calculated["relevant_ligand_atoms"]
    assert archived["relevant_protein_atoms"] == calculated["relevant_protein_atoms"]
    assert "relative_path" not in result["artifact"]
    assert "occurrences" not in persisted_summary
    assert "crem_atom_mapping" not in persisted_summary
    assert "relative_path" not in json.dumps(persisted_summary)
    assert artifact["relative_path"] == (
        f"artifacts/analyses/prolif/{result['analysis_id']}.json.gz"
    )
    archived_type_counts = {}
    for item in archived["occurrences"]:
        kind = item["interaction"]
        archived_type_counts[kind] = archived_type_counts.get(kind, 0) + 1
    assert result["total_occurrence_count"] == len(archived["occurrences"])
    assert result["unique_interacting_residue_count"] == len({
        item["protein_residue"] for item in archived["occurrences"]
    })
    assert result["counts_by_interaction_type"] == dict(sorted(archived_type_counts.items()))
    assert sorted(canonical_json(item) for item in archived["occurrences"]) == sorted(
        canonical_json(item) for item in calculated["interactions"]
    )

    first = service.get_interaction_details(result["analysis_id"], limit=1)
    assert first["view"] == "residues"
    assert first["total_records"] == 2
    assert first["records"] == [{
        "protein_residue": "ASP10.A", "occurrence_count": 2,
        "counts_by_interaction": {"HBAcceptor": 2},
    }]
    assert first["has_more"] is True
    second = service.get_interaction_details(
        result["analysis_id"], limit=1, cursor=first["next_cursor"],
    )
    assert service.get_interaction_details(result["analysis_id"], limit=1) == first
    assert second["records"][0]["protein_residue"] == "TYR20.A"
    assert second["has_more"] is False

    occurrences = service.get_interaction_details(
        result["analysis_id"], view="occurrences",
        protein_residue="ASP10.A", interaction="HBAcceptor",
    )
    assert occurrences["total_records"] == 2
    assert [item["metadata"]["distance"] for item in occurrences["records"]] == [2.8, 3.0]
    assert len(canonical_json(first).encode()) <= 32 * 1024
    assert len(canonical_json(occurrences).encode()) <= 32 * 1024
    ligand_atoms = service.get_interaction_details(
        result["analysis_id"], view="ligand_atoms",
    )
    assert [item["crem_atom_id"] for item in ligand_atoms["records"]] == [1, 2]
    protein_atoms = service.get_interaction_details(
        result["analysis_id"], view="protein_atoms",
    )
    assert protein_atoms["records"] == calculated["relevant_protein_atoms"]
    with pytest.raises(ConfigurationError, match="filters apply only"):
        service.get_interaction_details(
            result["analysis_id"], view="ligand_atoms", interaction="Hydrophobic",
        )
    with pytest.raises(ConfigurationError, match="cursor does not match"):
        service.get_interaction_details(
            result["analysis_id"], view="occurrences", cursor=first["next_cursor"],
        )
    occurrence_page = service.get_interaction_details(
        result["analysis_id"], view="occurrences", limit=1,
    )
    with pytest.raises(ConfigurationError, match="cursor does not match"):
        service.get_interaction_details(
            result["analysis_id"], view="occurrences", protein_residue="ASP10.A",
            cursor=occurrence_page["next_cursor"],
        )
    with pytest.raises(ConfigurationError, match="cursor does not match"):
        service.get_interaction_details(
            changed_input["analysis_id"], cursor=first["next_cursor"],
        )
    with pytest.raises(ConfigurationError, match="limit must be"):
        service.get_interaction_details(result["analysis_id"], limit=0)
    with pytest.raises(ConfigurationError, match="limit must be"):
        service.get_interaction_details(result["analysis_id"], limit=101)
    assert len(calculation_calls) == 2

    artifact_path.unlink()
    with pytest.raises(StateError, match="cannot be read"):
        service.get_interaction_details(result["analysis_id"])
    artifact_path.write_bytes(compressed + b"tampered")
    with pytest.raises(StateError, match="differs from its authoritative record"):
        service.get_interaction_details(result["analysis_id"])
    with pytest.raises(StateError, match="differs from its authoritative record"):
        service.analyze_interactions(
            "pose-01", protein, receptor_logical_name="protein_h.pdb",
        )
    assert len(calculation_calls) == 2


def test_interaction_details_never_silently_truncates_one_occurrence(monkeypatch, repo, tmp_path):
    _stored_pose(repo)
    protein = tmp_path / "protein_h.pdb"
    protein.write_text("MODEL\nENDMDL\n")
    calculated = {
        "mol_id": "pose-01", "smiles": "CCO",
        "prolif_version": "test", "prolif_provenance": None,
        "crem_atom_mapping": {"status": "exact", "atoms": []},
        "relevant_ligand_atoms": [], "relevant_protein_atoms": [],
        "interactions": [{
            "ligand_residue": "LIG1", "protein_residue": "RES1.A",
            "interaction": "Hydrophobic", "metadata": {"payload": "x" * (33 * 1024)},
            "ligand_pose_atom_ids": [], "protein_atom_ids": [],
            "crem_atom_ids": [],
        }],
    }
    monkeypatch.setattr(
        "crem_agent.service.calculate_interactions", lambda *args, **kwargs: calculated,
    )
    service = AgentService(repo.path)
    result = service.analyze_interactions("pose-01", protein)

    with pytest.raises(StateError, match="one ProLIF detail record exceeds"):
        service.get_interaction_details(result["analysis_id"], view="occurrences")


def test_prolif_detail_reader_rejects_oversized_decompression(monkeypatch, repo, tmp_path):
    _stored_pose(repo)
    protein = tmp_path / "protein_h.pdb"
    protein.write_text("MODEL\nENDMDL\n")
    monkeypatch.setattr("crem_agent.service.calculate_interactions", lambda *args, **kwargs: {
        "mol_id": "pose-01", "smiles": "CCO", "prolif_version": "test",
        "prolif_provenance": None,
        "crem_atom_mapping": {"status": "exact", "atoms": []},
        "relevant_ligand_atoms": [], "relevant_protein_atoms": [], "interactions": [],
    })
    service = AgentService(repo.path)
    analysis_id = service.analyze_interactions("pose-01", protein)["analysis_id"]
    monkeypatch.setattr("crem_agent.service._PROLIF_ARTIFACT_MAX_BYTES", 64)
    with pytest.raises(StateError, match="decompression safety limit"):
        service.get_interaction_details(analysis_id)


def test_prolif_artifact_publication_failure_rolls_back(monkeypatch, repo, tmp_path):
    _stored_pose(repo)
    protein = tmp_path / "protein_h.pdb"
    protein.write_text("MODEL\nENDMDL\n")
    monkeypatch.setattr("crem_agent.service.calculate_interactions", lambda *args, **kwargs: {
        "mol_id": "pose-01", "smiles": "CCO", "prolif_version": "test",
        "prolif_provenance": None,
        "crem_atom_mapping": {"status": "exact", "atoms": []},
        "relevant_ligand_atoms": [], "relevant_protein_atoms": [], "interactions": [],
    })
    monkeypatch.setattr(
        "crem_agent.service.os.replace",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("publication failed")),
    )

    with pytest.raises(OSError, match="publication failed"):
        AgentService(repo.path).analyze_interactions("pose-01", protein)

    with connect(repo.path, readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM agent_analyses").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM agent_artifacts").fetchone()[0] == 0
    artifact_root = repo.path.parent / "artifacts" / "analyses" / "prolif"
    assert not artifact_root.exists() or list(artifact_root.iterdir()) == []


def test_prolif_inconsistent_atom_mapping_is_not_persisted(monkeypatch, repo, tmp_path):
    _stored_pose(repo)
    protein = tmp_path / "protein_h.pdb"
    protein.write_text("MODEL\nENDMDL\n")
    monkeypatch.setattr("crem_agent.service.calculate_interactions", lambda *args, **kwargs: {
        "mol_id": "pose-01", "smiles": "CCO", "prolif_version": "test",
        "prolif_provenance": None,
        "crem_atom_mapping": {
            "status": "exact",
            "atoms": [{"pose_atom_id": 2, "crem_atom_id": 2, "element": "O"}],
        },
        "relevant_ligand_atoms": [
            {"pose_atom_id": 2, "crem_atom_id": 1, "element": "O"},
        ],
        "relevant_protein_atoms": [],
        "interactions": [],
    })

    with pytest.raises(StateError, match="disagrees with its CReM mapping"):
        AgentService(repo.path).analyze_interactions("pose-01", protein)

    with connect(repo.path, readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM agent_analyses").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM agent_artifacts").fetchone()[0] == 0


def test_prolif_nonfinite_native_metadata_is_not_persisted(monkeypatch, repo, tmp_path):
    _stored_pose(repo)
    protein = tmp_path / "protein_h.pdb"
    protein.write_text("MODEL\nENDMDL\n")
    monkeypatch.setattr("crem_agent.service.calculate_interactions", lambda *args, **kwargs: {
        "mol_id": "pose-01", "smiles": "CCO", "prolif_version": "test",
        "prolif_provenance": None,
        "crem_atom_mapping": {"status": "exact", "atoms": []},
        "relevant_ligand_atoms": [], "relevant_protein_atoms": [],
        "interactions": [{
            "ligand_residue": "LIG1", "protein_residue": "RES1.A",
            "interaction": "Hydrophobic", "metadata": {"distance": float("nan")},
            "ligand_pose_atom_ids": [], "protein_atom_ids": [], "crem_atom_ids": [],
        }],
    })

    with pytest.raises(StateError, match="not valid finite JSON"):
        AgentService(repo.path).analyze_interactions("pose-01", protein)

    with connect(repo.path, readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM agent_analyses").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM agent_artifacts").fetchone()[0] == 0


@pytest.mark.parametrize("hydrogens", ["none", "partial", "complete"])
@pytest.mark.parametrize("search_form", ["pose", "neutral"])
def test_prolif_completes_only_missing_ligand_hydrogens_and_preserves_pose(
        repo, tmp_path, monkeypatch, hydrogens, search_form):
    import prolif
    from rdkit.Chem import AllChem
    from conftest import add_seed
    from crem_agent.service import AgentService, _validate_prolif_payload

    original = Chem.AddHs(Chem.MolFromSmiles("C[NH3+]"))
    assert AllChem.EmbedMolecule(original, randomSeed=42) == 0
    if hydrogens == "none":
        original = Chem.RemoveHs(original)
    elif hydrogens == "partial":
        # Existing C-H vertices coexist with missing N-H vertices.
        original = Chem.AddHs(Chem.RemoveHs(original), onlyOnAtoms=[0], addCoords=True)
    block = Chem.MolToMolBlock(original)
    original = Chem.MolFromMolBlock(block, removeHs=False)
    before_coordinates = original.GetConformer().GetPositions().copy()
    before_charges = [atom.GetFormalCharge() for atom in original.GetAtoms()]
    prepared = Chem.AddHs(original, addCoords=True)
    nitrogen = next(atom for atom in prepared.GetAtoms() if atom.GetSymbol() == "N")
    donor_h = next(atom for atom in nitrogen.GetNeighbors() if atom.GetSymbol() == "H")
    n_pos = prepared.GetConformer().GetAtomPosition(nitrogen.GetIdx())
    h_pos = prepared.GetConformer().GetAtomPosition(donor_h.GetIdx())
    direction = h_pos - n_pos
    direction.Normalize()
    acceptor = n_pos + direction * 2.8
    protein = Chem.MolFromSmiles("[O-]C=O")
    for atom in protein.GetAtoms():
        info = Chem.AtomPDBResidueInfo()
        info.SetName(f" {atom.GetSymbol():<3}")
        info.SetResidueName("ASP")
        info.SetResidueNumber(2)
        atom.SetMonomerInfo(info)
    conformer = Chem.Conformer(3)
    conformer.Set3D(True)
    conformer.SetAtomPosition(0, acceptor)
    conformer.SetAtomPosition(1, acceptor + direction * 1.3)
    conformer.SetAtomPosition(2, acceptor + direction * 2.5)
    protein.AddConformer(conformer)
    receptor = tmp_path / "protein.pdb"
    receptor.write_text("test receptor fixture")
    monkeypatch.setattr(Chem, "MolFromPDBFile", lambda *args, **kwargs: Chem.Mol(protein))

    real_generate = prolif.Fingerprint.generate
    generated = []

    def check_geometry(self, ligand, protein_mol, **kwargs):
        generated.append(ligand)
        assert ligand.GetNumAtoms() == prepared.GetNumAtoms()
        for i in range(original.GetNumAtoms()):
            assert list(ligand.GetConformer().GetAtomPosition(i)) == list(before_coordinates[i])
            assert ligand.GetAtomWithIdx(i).GetFormalCharge() == before_charges[i]
        assert Chem.MolToSmiles(Chem.RemoveHs(ligand)) == "C[NH3+]"
        return real_generate(self, ligand, protein_mol, **kwargs)

    monkeypatch.setattr(prolif.Fingerprint, "generate", check_geometry)
    add_seed(repo, smiles="CN" if search_form == "neutral" else "C[NH3+]", score=-7.2)
    with connect(repo.path) as conn:
        conn.execute("UPDATE mols SET mol_block=? WHERE id='seed-01'", (block,))
        if search_form == "neutral":
            conn.execute("UPDATE mols SET smi_input='C[NH3+]',smi_protonated='C[NH3+]' WHERE id='seed-01'")
    service = AgentService(repo.path)
    result = service.analyze_interactions("seed-01", receptor, interactions=["HBDonor"])
    assert result["total_occurrence_count"] >= 1
    prep = result["ligand_preparation"]
    assert prep["added_hydrogen_count"] == prepared.GetNumAtoms() - original.GetNumAtoms()
    assert prep["protonation_state"] == "preserved"
    assert len(generated) == 1
    atoms = service.get_interaction_details(result["analysis_id"], view="ligand_atoms")["records"]
    for atom in atoms:
        index = atom["analysis_atom_id"]
        if index >= original.GetNumAtoms():
            assert atom["pose_atom_id"] is None
            assert atom["crem_atom_id"] is None
            assert atom["derived_hydrogen"] is True
            assert atom["element"] == "H"
        else:
            assert atom["pose_atom_id"] == index
            assert atom["derived_hydrogen"] is False
    if hydrogens != "complete":
        assert any(atom["derived_hydrogen"] for atom in atoms)
    details = service.get_interaction_details(result["analysis_id"], view="occurrences")["records"]
    assert len(details) == result["total_occurrence_count"]
    assert all(len(item["ligand_analysis_atom_ids"]) == len(item["ligand_pose_atom_ids"]) for item in details)
    archived = service._interaction_archive(result["analysis_id"])
    if search_form == "neutral":
        assert archived["smiles"] == "CN"
        assert all(a["formal_charge"] == 0 for a in archived["crem_atom_mapping"]["atoms"])
        assert any(a["element"] == "N" and a["formal_charge"] == 1 for a in atoms)
    assert archived["schema_version"] == 3
    _validate_prolif_payload(archived)
    assert archived["pose_hashes"]["mol_block_sha256"] == hashlib.sha256(block.encode()).hexdigest()
    if hydrogens != "complete":
        bad = json.loads(json.dumps(archived))
        derived = next(atom for atom in bad["relevant_ligand_atoms"] if atom["derived_hydrogen"])
        derived["pose_atom_id"] = 0
        with pytest.raises(StateError, match="analysis atom disagrees"):
            _validate_prolif_payload(bad)
        del derived["pose_atom_id"]
        with pytest.raises(StateError, match="analysis atom disagrees"):
            _validate_prolif_payload(bad)
    again = service.analyze_interactions("seed-01", receptor, interactions=["HBDonor"])
    assert again["cache_hit"] is True
    assert len(generated) == 1
    with connect(repo.path, readonly=True) as conn:
        assert tuple(conn.execute("SELECT mol_block,docking_score FROM mols WHERE id='seed-01'").fetchone()) == (block, -7.2)
