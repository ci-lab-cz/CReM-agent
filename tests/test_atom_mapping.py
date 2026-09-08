import json
from types import SimpleNamespace

import pytest
from rdkit import Chem

from crem_agent.analysis import ligand_atom_mapping, ligand_atom_mapping_with_preparation, analyze_interactions
from crem_agent.crem_adapter import CReMDatabase


def _meeko_smiles_index_pairs(pdbqt: str) -> list[tuple[int, int]]:
    values = []
    for line in pdbqt.splitlines():
        if line.startswith("REMARK SMILES IDX "):
            values.extend(map(int, line.split()[3:]))
    assert len(values) % 2 == 0
    return list(zip(values[::2], values[1::2]))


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
    occurrence = {"indices": {"ligand": (2,)}, "parent_indices": {"ligand": (0, 8)}}
    monkeypatch.setattr(prolif, "Fingerprint", lambda **kw: SimpleNamespace(
        generate=lambda *a, **kw: {("LIG1", "RES1"): {"HBAcceptor": (occurrence,)}}))
    result = analyze_interactions(repo, "1", tmp_path / "protein.pdb")
    assert result["interactions"][0]["crem_atom_ids"] == [2, None]
    assert result["interactions"][0]["metadata"]["indices"]["ligand"] == [2]
    assert len(result["crem_atom_mapping"]["atoms"]) == 3
