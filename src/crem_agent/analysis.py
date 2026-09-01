from __future__ import annotations

import json
from pathlib import Path

from rdkit import Chem

from .errors import ConfigurationError, StateError
from .repository import RunRepository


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
                })
    provenance = dependency_provenance(("prolif",))["prolif"]
    return {"mol_id": mol_id, "prolif_version": importlib.metadata.version("prolif"),
            "prolif_provenance": provenance, "interactions": records}

