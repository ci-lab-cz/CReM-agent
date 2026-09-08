from __future__ import annotations

import hashlib
import json
from pathlib import Path

from rdkit import Chem

from .errors import ConfigurationError, StateError
from .repository import RunRepository
from .chemistry import mol_from_smiles


def ligand_atom_mapping(smiles: str, pose: Chem.Mol, mol_block: str) -> dict:
    """Map only uniquely verified heavy atoms to inspect_atoms' input index space."""
    parent = mol_from_smiles(smiles)
    reference = Chem.Mol(parent)
    target = Chem.Mol(pose)
    for mol in (reference, target):
        for atom in mol.GetAtoms():
            atom.SetIntProp("_mapping_original_index", atom.GetIdx())
    if any(atom.GetAtomicNum() == 1 and atom.GetIsotope() for mol in (reference, target)
           for atom in mol.GetAtoms()):
        return {
            "status": "unavailable", "reason": "isotope-labelled hydrogens cannot be mapped safely",
            "input_smiles": smiles, "input_smiles_sha256": hashlib.sha256(smiles.encode()).hexdigest(),
            "pose_sha256": hashlib.sha256(mol_block.encode()).hexdigest(),
            "atom_id_basis": "zero-based inspect_atoms IDs for this exact input_smiles",
            "method": "unique_chirality_aware_heavy_atom_graph_match", "atoms": [],
        }
    # Remove all explicit hydrogen vertices for matching; never invent parent H IDs.
    reference = Chem.RemoveAllHs(reference)
    target = Chem.RemoveAllHs(target)
    result = {
        "status": "unavailable", "reason": None, "input_smiles": smiles,
        "input_smiles_sha256": hashlib.sha256(smiles.encode()).hexdigest(),
        "pose_sha256": hashlib.sha256(mol_block.encode()).hexdigest(),
        "atom_id_basis": "zero-based inspect_atoms IDs for this exact input_smiles",
        "method": "unique_chirality_aware_heavy_atom_graph_match", "atoms": [],
    }
    if reference.GetNumAtoms() != target.GetNumAtoms() or reference.GetNumBonds() != target.GetNumBonds():
        result["reason"] = "heavy-atom topology differs from parent"
        return result
    # Canonical equality checks charge, isotopes, bond orders and assigned stereo too.
    if Chem.MolToSmiles(reference) != Chem.MolToSmiles(target):
        result["reason"] = "parent and pose differ in chemistry, protonation, or stereochemistry"
        return result
    matches = target.GetSubstructMatches(reference, uniquify=False, useChirality=True, maxMatches=2)
    if len(matches) != 1:
        result["reason"] = "ambiguous atom correspondence" if matches else "no validated atom correspondence"
        return result
    pairs = []
    for reference_idx, target_idx in enumerate(matches[0]):
        parent_idx = reference.GetAtomWithIdx(reference_idx).GetIntProp("_mapping_original_index")
        pose_idx = target.GetAtomWithIdx(target_idx).GetIntProp("_mapping_original_index")
        pairs.append((parent_idx, pose_idx))
    result["atoms"] = _mapped_atom_records(parent, pose, pairs)
    result["status"] = "exact"
    return result


def _mapped_atom_records(parent: Chem.Mol, pose: Chem.Mol, pairs) -> list[dict]:
    """Describe a complete parent/CReM-to-pose heavy-atom correspondence."""
    conformer = pose.GetConformer() if pose.GetNumConformers() else None
    atoms = []
    for parent_idx, pose_idx in pairs:
        atom = parent.GetAtomWithIdx(parent_idx)
        item = {"crem_atom_id": parent_idx, "pose_atom_id": pose_idx,
                "element": atom.GetSymbol(), "formal_charge": atom.GetFormalCharge(),
                "aromatic": atom.GetIsAromatic(),
                "total_hydrogens": atom.GetTotalNumHs(),
                "neighbors": sorted(a.GetIdx() for a in atom.GetNeighbors())}
        if conformer is not None:
            item["coordinates_angstrom"] = list(conformer.GetAtomPosition(pose_idx))
        atoms.append(item)
    atoms.sort(key=lambda atom: atom["crem_atom_id"])
    return atoms


def _meeko_pose_smiles(raw_block: str | None) -> str | None:
    for line in (raw_block or "").splitlines():
        if line.startswith("REMARK SMILES ") and not line.startswith("REMARK SMILES IDX"):
            fields = line.split(maxsplit=2)
            return fields[2] if len(fields) == 3 else None
    return None


def _same_indexed_molecule(left: Chem.Mol, right: Chem.Mol) -> bool:
    if left.GetNumAtoms() != right.GetNumAtoms() or left.GetNumBonds() != right.GetNumBonds():
        return False
    atom_key = lambda atom: (atom.GetAtomicNum(), atom.GetIsotope(), atom.GetFormalCharge(),
                             atom.GetIsAromatic(), atom.GetChiralTag())
    if any(atom_key(left.GetAtomWithIdx(i)) != atom_key(right.GetAtomWithIdx(i))
           for i in range(left.GetNumAtoms())):
        return False
    bond_key = lambda bond: (min(bond.GetBeginAtomIdx(), bond.GetEndAtomIdx()),
                             max(bond.GetBeginAtomIdx(), bond.GetEndAtomIdx()),
                             bond.GetBondType(), bond.GetIsAromatic(), bond.GetStereo())
    return sorted(map(bond_key, left.GetBonds())) == sorted(map(bond_key, right.GetBonds()))


def _same_indexed_connectivity(left: Chem.Mol, right: Chem.Mol) -> bool:
    """Compare an indexed heavy-atom graph while allowing protonation-state changes."""
    if left.GetNumAtoms() != right.GetNumAtoms() or left.GetNumBonds() != right.GetNumBonds():
        return False
    atom_key = lambda atom: (atom.GetAtomicNum(), atom.GetIsotope(), atom.GetIsAromatic(),
                             atom.GetNumRadicalElectrons(), atom.GetChiralTag())
    if any(atom_key(left.GetAtomWithIdx(i)) != atom_key(right.GetAtomWithIdx(i))
           for i in range(left.GetNumAtoms())):
        return False
    bond_key = lambda bond: (min(bond.GetBeginAtomIdx(), bond.GetEndAtomIdx()),
                             max(bond.GetBeginAtomIdx(), bond.GetEndAtomIdx()),
                             bond.GetBondType(), bond.GetStereo())
    return sorted(map(bond_key, left.GetBonds())) == sorted(map(bond_key, right.GetBonds()))


def _same_mapped_connectivity(left: Chem.Mol, right: Chem.Mol, match: tuple[int, ...]) -> bool:
    """Validate one full heavy-atom isomorphism, allowing only charge/H changes."""
    if (len(match) != left.GetNumAtoms() or len(set(match)) != right.GetNumAtoms()
            or left.GetNumAtoms() != right.GetNumAtoms()
            or left.GetNumBonds() != right.GetNumBonds()):
        return False
    atom_key = lambda atom: (atom.GetAtomicNum(), atom.GetIsotope(), atom.GetIsAromatic(),
                             atom.GetNumRadicalElectrons(), atom.GetChiralTag())
    if any(atom_key(left.GetAtomWithIdx(i)) != atom_key(right.GetAtomWithIdx(match[i]))
           for i in range(left.GetNumAtoms())):
        return False
    for bond in left.GetBonds():
        other = right.GetBondBetweenAtoms(match[bond.GetBeginAtomIdx()], match[bond.GetEndAtomIdx()])
        if other is None or (bond.GetBondType(), bond.GetStereo()) != (
                other.GetBondType(), other.GetStereo()):
            return False
    return True


def ligand_atom_mapping_with_preparation(
    smiles: str, pose: Chem.Mol, mol_block: str, raw_block: str | None,
) -> dict:
    """Prefer Meeko's preserved SMILES order, then use conservative graph matching."""
    pose_smiles = _meeko_pose_smiles(raw_block)
    if pose_smiles is None:
        return ligand_atom_mapping(smiles, pose, mol_block)
    parent = mol_from_smiles(smiles)
    if any(atom.GetAtomicNum() == 1 and atom.GetIsotope() for atom in parent.GetAtoms()):
        return ligand_atom_mapping(smiles, pose, mol_block)
    canonical_parent = Chem.MolToSmiles(parent, canonical=True, isomericSmiles=True)
    if not parent.HasProp("_smilesAtomOutputOrder"):
        return ligand_atom_mapping(smiles, pose, mol_block)
    try:
        output_order = json.loads(parent.GetProp("_smilesAtomOutputOrder").replace(",]", "]"))
    except (ValueError, TypeError):
        return ligand_atom_mapping(smiles, pose, mol_block)
    target = Chem.RemoveAllHs(Chem.Mol(pose))
    prepared = mol_from_smiles(pose_smiles)
    if len(output_order) != target.GetNumAtoms() or not _same_indexed_molecule(prepared, target):
        return ligand_atom_mapping(smiles, pose, mol_block)
    canonical_parent_mol = mol_from_smiles(canonical_parent)
    if _same_indexed_connectivity(canonical_parent_mol, prepared):
        pairs = [(parent_idx, pose_idx) for pose_idx, parent_idx in enumerate(output_order)]
        status = "exact"
        method = ("validated_meeko_smiles_output_order" if canonical_parent == pose_smiles
                  else "validated_meeko_smiles_output_order_with_protonation")
        equivalent_mapping_count = 1
    else:
        # Meeko's prepared SMILES is validated against the stored pose above. Match
        # that indexed graph back to the exact parent SMILES atom space used by CReM.
        # A complete graph automorphism is safe for symmetric atoms; never combine
        # independently selected per-atom correspondences.
        match_limit = 4097
        matches = prepared.GetSubstructMatches(
            parent, uniquify=False, useChirality=True, maxMatches=match_limit)
        matches = tuple(match for match in matches
                        if _same_mapped_connectivity(parent, prepared, match))
        if not matches or len(matches) == match_limit:
            return ligand_atom_mapping(smiles, pose, mol_block)
        selected = min(matches)
        pairs = list(enumerate(selected))
        equivalent_mapping_count = len(matches)
        status = "exact" if len(matches) == 1 else "symmetry_equivalent"
        method = "validated_meeko_graph_isomorphism_with_protonation"
    return {
        "status": status, "reason": None, "input_smiles": smiles,
        "input_smiles_sha256": hashlib.sha256(smiles.encode()).hexdigest(),
        "pose_sha256": hashlib.sha256(mol_block.encode()).hexdigest(),
        "atom_id_basis": "zero-based inspect_atoms IDs for this exact input_smiles",
        "method": method, "prepared_smiles": pose_smiles,
        "equivalent_mapping_count": equivalent_mapping_count,
        "atoms": _mapped_atom_records(parent, pose, pairs),
    }


def _jsonable(value):
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if hasattr(value, "tolist"):
        return value.tolist()
    if hasattr(value, "item"):
        return value.item()
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def inspect_pose(repo: RunRepository, mol_id: str) -> dict:
    row = repo.molecule(mol_id)["molecule"]
    if row["docking_status"] != "SUCCESS" or not row["mol_block"]:
        raise StateError("a successful stored mol_block is required")
    mol = Chem.MolFromMolBlock(row["mol_block"], removeHs=False)
    if mol is None:
        raise StateError("stored mol_block cannot be parsed")
    conformer = mol.GetConformer() if mol.GetNumConformers() else None
    atoms = []
    for atom in mol.GetAtoms():
        item = {"atom_id": atom.GetIdx(), "element": atom.GetSymbol()}
        if conformer:
            point = conformer.GetAtomPosition(atom.GetIdx())
            item["coordinates"] = [point.x, point.y, point.z]
        atoms.append(item)
    return {"mol_id": mol_id, "docking_score": row["docking_score"], "smiles": row["smi"], "atoms": atoms,
            "crem_atom_mapping": ligand_atom_mapping_with_preparation(
                row["smi"], mol, row["mol_block"], row["raw_block"]),
            "raw_block_available": bool(row["raw_block"])}


def inspect_target(receptor: Path, docking_config: Path | None = None) -> dict:
    if not receptor.is_file():
        raise ConfigurationError(f"receptor not found: {receptor}")
    suffix = receptor.suffix.lower()
    if suffix in {".pdb", ".ent"}:
        mol = Chem.MolFromPDBFile(str(receptor), removeHs=False, sanitize=False)
    elif suffix in {".mol", ".sdf"}:
        mol = Chem.MolFromMolFile(str(receptor), removeHs=False, sanitize=False)
    else:
        mol = None
    output = {"receptor": str(receptor), "format": suffix, "rdkit_atoms": mol.GetNumAtoms() if mol else None}
    if docking_config:
        try:
            import yaml
            output["docking_config"] = _jsonable(yaml.safe_load(docking_config.read_text()) or {})
        except Exception as exc:
            raise ConfigurationError(f"cannot parse docking config: {exc}") from exc
    return output


def analyze_interactions(repo: RunRepository, mol_id: str, receptor: Path, interactions="all") -> dict:
    """Calculate a ProLIF interaction fingerprint only when the agent requests it."""
    try:
        import prolif as plf
        import importlib.metadata
        from crem_agent.util import dependency_provenance
    except ImportError as exc:
        raise ConfigurationError("ProLIF analysis dependencies are unavailable") from exc
    row = repo.molecule(mol_id)["molecule"]
    if not row["mol_block"]:
        raise StateError("stored docking pose is required for interaction analysis")
    ligand_mol = Chem.MolFromMolBlock(row["mol_block"], removeHs=False, sanitize=True)
    protein_mol = Chem.MolFromPDBFile(str(receptor), removeHs=False, sanitize=True)
    if ligand_mol is None or protein_mol is None:
        raise StateError("ligand pose or receptor could not be parsed with explicit hydrogens")
    ligand = plf.Molecule(ligand_mol)
    mapping = ligand_atom_mapping_with_preparation(
        row["smi"], ligand, row["mol_block"], row["raw_block"])
    mapped_atoms = {a["pose_atom_id"]: a["crem_atom_id"] for a in mapping["atoms"]}
    protein = plf.Molecule(protein_mol)
    fingerprint = plf.Fingerprint(interactions=interactions, count=True)
    result = fingerprint.generate(ligand, protein, metadata=True)
    records = []
    for pair, kinds in result.items():
        ligand_residue, protein_residue = pair
        for interaction, occurrences in kinds.items():
            for occurrence in occurrences:
                records.append({
                    "ligand_residue": str(ligand_residue), "protein_residue": str(protein_residue),
                    "interaction": interaction, "metadata": _jsonable(occurrence),
                    "crem_atom_ids": [mapped_atoms.get(int(i)) for i in
                                      occurrence.get("parent_indices", {}).get("ligand", [])]
                                     if mapping["status"] in {"exact", "symmetry_equivalent"} and
                                     "ligand" in occurrence.get("parent_indices", {}) else None,
                })
    provenance = dependency_provenance(("prolif",))["prolif"]
    return {"mol_id": mol_id, "prolif_version": importlib.metadata.version("prolif"),
            "prolif_provenance": provenance, "crem_atom_mapping": mapping, "interactions": records}
