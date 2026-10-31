from __future__ import annotations

import hashlib
import json
import math
import operator
from collections import Counter
from pathlib import Path

from rdkit import Chem

from .errors import ConfigurationError, StateError
from .repository import RunRepository
from .chemistry import canonical_smiles, mol_from_smiles, pose_heavy_atom_matches
from .schema import connect


_POSE_ATOM_DEFAULT_LIMIT = 25
_POSE_ATOM_MAX_LIMIT = 100
_POSE_RESPONSE_MAX_BYTES = 32 * 1024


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
    *, input_pose_smiles: str | None = None,
) -> dict:
    """Prefer Meeko's preserved SMILES order, then use conservative graph matching."""
    pose_smiles = _meeko_pose_smiles(raw_block)
    if pose_smiles is None and input_pose_smiles is not None:
        if canonical_smiles(pose) == canonical_smiles(input_pose_smiles):
            matches = pose_heavy_atom_matches(smiles, pose)
            if matches:
                return {
                    "status": "exact" if len(matches) == 1 else "symmetry_equivalent",
                    "reason": None, "input_smiles": smiles,
                    "input_smiles_sha256": hashlib.sha256(smiles.encode()).hexdigest(),
                    "pose_sha256": hashlib.sha256(mol_block.encode()).hexdigest(),
                    "atom_id_basis": "zero-based inspect_atoms IDs for this exact input_smiles",
                    "method": "validated_supplied_search_pose_isomorphism",
                    "prepared_smiles": input_pose_smiles,
                    "equivalent_mapping_count": len(matches),
                    "atoms": _mapped_atom_records(mol_from_smiles(smiles), pose,
                                                  list(enumerate(matches[0]))),
                }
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


def _interaction_atom_record(mol: Chem.Mol, atom_id: int, *, ligand: bool,
                             crem_atom_id: int | None = None,
                             original_atom_count: int | None = None) -> dict:
    if atom_id < 0 or atom_id >= mol.GetNumAtoms():
        raise StateError("ProLIF returned an atom index outside its parent molecule")
    atom = mol.GetAtomWithIdx(atom_id)
    record = {
        "pose_atom_id" if ligand else "protein_atom_id": atom_id,
        "element": atom.GetSymbol(),
        "atomic_number": atom.GetAtomicNum(),
        "formal_charge": atom.GetFormalCharge(),
        "aromatic": atom.GetIsAromatic(),
        "hybridization": str(atom.GetHybridization()),
    }
    if ligand:
        record["crem_atom_id"] = crem_atom_id
        if original_atom_count is not None:
            record["analysis_atom_id"] = atom_id
            record["pose_atom_id"] = atom_id if atom_id < original_atom_count else None
            record["derived_hydrogen"] = atom_id >= original_atom_count
    conformer = mol.GetConformer() if mol.GetNumConformers() else None
    if conformer is not None:
        point = conformer.GetAtomPosition(atom_id)
        coordinates = [float(point.x), float(point.y), float(point.z)]
        if not all(math.isfinite(value) for value in coordinates):
            raise StateError("ProLIF parent molecule contains non-finite coordinates")
        record["coordinates_angstrom"] = coordinates
    info = atom.GetPDBResidueInfo()
    if info is not None:
        record["pdb"] = {
            "atom_name": info.GetName().strip() or None,
            "atom_serial": info.GetSerialNumber(),
            "residue_name": info.GetResidueName().strip() or None,
            "residue_number": info.GetResidueNumber(),
            "chain": info.GetChainId().strip() or None,
            "insertion_code": info.GetInsertionCode().strip() or None,
            "hetero_atom": info.GetIsHeteroAtom(),
        }
    return record


def _interaction_parent_indices(occurrence: dict, side: str) -> list[int]:
    if not isinstance(occurrence, dict):
        raise StateError("ProLIF interaction metadata are invalid")
    parent_indices = occurrence.get("parent_indices", {})
    if not isinstance(parent_indices, dict):
        raise StateError("ProLIF interaction parent_indices are invalid")
    raw = parent_indices.get(side, [])
    if not isinstance(raw, (list, tuple)):
        raise StateError("ProLIF interaction parent_indices are invalid")
    result = []
    try:
        for value in raw:
            if isinstance(value, bool):
                raise TypeError
            atom_id = operator.index(value)
            if atom_id < 0:
                raise ValueError
            result.append(atom_id)
    except (TypeError, ValueError) as exc:
        raise StateError("ProLIF interaction parent_indices are invalid") from exc
    return result


def _load_pose(repo: RunRepository, mol_id: str):
    row = repo.molecule(mol_id)["molecule"]
    if row["docking_status"] != "SUCCESS" or not row["mol_block"]:
        raise StateError("a successful stored mol_block is required")
    mol = Chem.MolFromMolBlock(row["mol_block"], removeHs=False)
    if mol is None:
        raise StateError("stored mol_block cannot be parsed")
    mapping = ligand_atom_mapping_with_preparation(
        row["smi"], mol, row["mol_block"], row["raw_block"],
        input_pose_smiles=row.get("smi_protonated"))
    return row, mol, mapping


def _protein_element(atom_name: str, element_field: str) -> str:
    element = element_field.strip().title()
    if element:
        return element
    letters = "".join(character for character in atom_name if character.isalpha())
    return letters[:1].upper() or "?"


def _read_protein_atoms(protein: Path) -> list[dict]:
    records = []
    try:
        lines = protein.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        raise StateError("archived analysis protein cannot be read") from exc
    for line_number, line in enumerate(lines, 1):
        if not line.startswith(("ATOM  ", "HETATM")):
            continue
        try:
            coordinates = [float(line[30:38]), float(line[38:46]), float(line[46:54])]
        except (ValueError, IndexError):
            continue
        if not all(math.isfinite(value) for value in coordinates):
            continue
        atom_name = line[12:16].strip()
        try:
            atom_serial = int(line[6:11])
        except ValueError:
            atom_serial = None
        try:
            residue_number = int(line[22:26])
        except ValueError:
            residue_number = None
        records.append({
            "protein_atom_id": atom_serial,
            "protein_atom_name": atom_name or None,
            "protein_element": _protein_element(
                atom_name, line[76:78] if len(line) >= 78 else ""
            ),
            "protein_residue": {
                "name": line[17:20].strip() or None,
                "number": residue_number,
                "chain": line[21:22].strip() or None,
                "insertion_code": line[26:27].strip() or None,
            },
            "record_type": line[:6].strip(),
            "coordinates_angstrom": coordinates,
            "_stable_order": (atom_serial is None, atom_serial or line_number, line_number),
        })
    return records


def _closest_protein_atom(coordinates, protein_atoms: list[dict]) -> dict | None:
    if coordinates is None or not protein_atoms:
        return None
    closest = min(
        protein_atoms,
        key=lambda atom: (
            sum((coordinates[index] - atom["coordinates_angstrom"][index]) ** 2
                for index in range(3)),
            atom["_stable_order"],
        ),
    )
    distance = math.sqrt(sum(
        (coordinates[index] - closest["coordinates_angstrom"][index]) ** 2
        for index in range(3)
    ))
    return {
        key: value for key, value in closest.items()
        if key not in {"coordinates_angstrom", "_stable_order"}
    } | {"distance_angstrom": distance}


def _protein_context(
    protein: Path | None, logical_name: str | None,
) -> tuple[list[dict], dict]:
    if protein is None:
        return [], {"available": False, "reason": "no analysis protein is configured"}
    atoms = _read_protein_atoms(protein)
    if not atoms:
        return [], {
            "available": False,
            "reason": "analysis protein has no readable atom coordinates",
        }
    return atoms, {
        "available": True,
        "source": logical_name,
        "protein_atom_count": len(atoms),
    }


def _coordinates(conformer, atom_id: int) -> list[float] | None:
    if conformer is None:
        return None
    point = conformer.GetAtomPosition(atom_id)
    coordinates = [float(point.x), float(point.y), float(point.z)]
    return coordinates if all(math.isfinite(value) for value in coordinates) else None


def _mapping_summary(mapping: dict) -> dict:
    summary = {
        key: mapping.get(key) for key in (
            "status", "reason", "method", "atom_id_basis", "input_smiles_sha256",
            "pose_sha256", "equivalent_mapping_count",
        ) if mapping.get(key) is not None
    }
    summary["mapped_heavy_atom_count"] = len(mapping["atoms"])
    return summary


def _prolif_analysis_ids(repo: RunRepository, mol_id: str) -> tuple[list[int], int]:
    with connect(repo.path, readonly=True) as conn:
        count = int(conn.execute(
            """SELECT COUNT(*) FROM agent_analyses
               WHERE mol_id=? AND analysis_type='PROLIF'""",
            (mol_id,),
        ).fetchone()[0])
        ids = [int(row[0]) for row in conn.execute(
            """SELECT analysis_id FROM agent_analyses
               WHERE mol_id=? AND analysis_type='PROLIF'
               ORDER BY analysis_id DESC LIMIT 100""",
            (mol_id,),
        )]
    return list(reversed(ids)), count


def inspect_pose(
    repo: RunRepository,
    mol_id: str,
    *,
    protein: Path | None = None,
    protein_logical_name: str | None = None,
    score_direction: str = "minimize",
) -> dict:
    """Return bounded pose metadata without placing atom coordinates in provider context."""
    row, mol, mapping = _load_pose(repo, mol_id)
    conformer = mol.GetConformer() if mol.GetNumConformers() else None
    heavy_atom_ids = [atom.GetIdx() for atom in mol.GetAtoms() if atom.GetAtomicNum() > 1]
    geometry_atom_ids = heavy_atom_ids or list(range(mol.GetNumAtoms()))
    points = [_coordinates(conformer, atom_id) for atom_id in geometry_atom_ids]
    points = [point for point in points if point is not None]
    centroid = (
        [sum(point[axis] for point in points) / len(points) for axis in range(3)]
        if points else None
    )
    minima = [min(point[axis] for point in points) for axis in range(3)] if points else None
    maxima = [max(point[axis] for point in points) for axis in range(3)] if points else None
    protein_atoms, protein_status = _protein_context(protein, protein_logical_name)
    mapped_by_pose = {
        atom["pose_atom_id"]: atom["crem_atom_id"] for atom in mapping["atoms"]
    }
    closest_candidates = []
    for atom_id in geometry_atom_ids:
        contact = _closest_protein_atom(_coordinates(conformer, atom_id), protein_atoms)
        if contact is not None:
            closest_candidates.append((contact["distance_angstrom"], atom_id, contact))
    if closest_candidates:
        _, atom_id, contact = min(closest_candidates, key=lambda item: (item[0], item[1]))
        closest_overall = {
            "available": True,
            "source": protein_status["source"],
            "ligand_basis": "heavy_atoms" if heavy_atom_ids else "all_atoms",
            "ligand_pose_atom_id": atom_id,
            "ligand_crem_atom_id": mapped_by_pose.get(atom_id),
            **contact,
        }
    else:
        closest_overall = {**protein_status, "available": False}
    prolif_analysis_ids, prolif_analysis_count = _prolif_analysis_ids(repo, mol_id)
    return {
        "mol_id": mol_id,
        "smiles": row["smi"],
        "docking_score": row["docking_score"],
        "score_direction": score_direction,
        "atom_counts": {"total": mol.GetNumAtoms(), "heavy": len(heavy_atom_ids)},
        "conformer_count": mol.GetNumConformers(),
        "conformer_available": conformer is not None,
        "has_3d": bool(conformer is not None and conformer.Is3D()),
        "geometry": {
            "basis": "heavy_atoms" if heavy_atom_ids else "all_atoms",
            "centroid_angstrom": centroid,
            "bounding_box_angstrom": None if minima is None else {
                "minimum": minima,
                "maximum": maxima,
                "dimensions": [maxima[axis] - minima[axis] for axis in range(3)],
            },
        },
        "crem_atom_mapping": _mapping_summary(mapping),
        "closest_protein_contact": closest_overall,
        "detail_available": {
            "pose_atoms": mol.GetNumAtoms() > 0,
            "mol_block": bool(row["mol_block"]),
            "raw_pose_block": bool(row["raw_block"]),
        },
        "prolif_analysis_ids": prolif_analysis_ids,
        "prolif_analysis_count": prolif_analysis_count,
        "prolif_analysis_ids_truncated": prolif_analysis_count > len(prolif_analysis_ids),
    }


def get_pose_atoms(
    repo: RunRepository,
    mol_id: str,
    *,
    protein: Path | None = None,
    protein_logical_name: str | None = None,
    offset: int = 0,
    limit: int = _POSE_ATOM_DEFAULT_LIMIT,
) -> dict:
    """Return one deterministic, size-bounded page of pose atoms and contacts."""
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ConfigurationError("offset must be a non-negative integer")
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or not 1 <= limit <= _POSE_ATOM_MAX_LIMIT
    ):
        raise ConfigurationError(
            f"limit must be an integer from 1 to {_POSE_ATOM_MAX_LIMIT}"
        )
    row, mol, mapping = _load_pose(repo, mol_id)
    conformer = mol.GetConformer() if mol.GetNumConformers() else None
    protein_atoms, protein_status = _protein_context(protein, protein_logical_name)
    mapped_by_pose = {atom["pose_atom_id"]: atom for atom in mapping["atoms"]}
    records = []
    for atom in list(mol.GetAtoms())[offset:offset + limit]:
        pose_atom_id = atom.GetIdx()
        parent = mapped_by_pose.get(pose_atom_id)
        coordinates = _coordinates(conformer, pose_atom_id)
        records.append({
            "pose_atom_id": pose_atom_id,
            "crem_atom_id": parent["crem_atom_id"] if parent else None,
            "element": atom.GetSymbol(),
            "parent": None if parent is None else {
                key: parent[key] for key in (
                    "element", "formal_charge", "aromatic", "total_hydrogens", "neighbors"
                )
            },
            "coordinates_angstrom": coordinates,
            "closest_protein_contact": _closest_protein_atom(coordinates, protein_atoms),
        })
    response = {
        "mol_id": mol_id,
        "smiles": row["smi"],
        "atom_mapping_status": mapping["status"],
        "protein_contact_status": protein_status,
        "total_atoms": mol.GetNumAtoms(),
        "offset": offset,
        "limit": limit,
        "returned": 0,
        "has_more": False,
        "next_offset": None,
        "atoms": [],
    }
    for record in records:
        candidate = {
            **response,
            "atoms": [*response["atoms"], record],
            "returned": len(response["atoms"]) + 1,
        }
        encoded = json.dumps(candidate, sort_keys=True, separators=(",", ":")).encode()
        if len(encoded) > _POSE_RESPONSE_MAX_BYTES - 128:
            break
        response = candidate
    if records and not response["atoms"]:
        raise StateError("one pose atom exceeds the bounded response size")
    next_offset = offset + len(response["atoms"])
    response["has_more"] = next_offset < mol.GetNumAtoms()
    response["next_offset"] = next_offset if response["has_more"] else None
    final_size = len(json.dumps(
        response, sort_keys=True, separators=(",", ":")
    ).encode())
    if final_size > _POSE_RESPONSE_MAX_BYTES:
        raise StateError("bounded pose atom response exceeded 32 KiB")
    return response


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
    original_atom_count = ligand_mol.GetNumAtoms()
    mapping = ligand_atom_mapping_with_preparation(
        row["smi"], ligand_mol, row["mol_block"], row["raw_block"],
        input_pose_smiles=row.get("smi_protonated"))
    mapped_atoms = {a["pose_atom_id"]: a["crem_atom_id"] for a in mapping["atoms"]}
    # Add only missing H vertices/coordinates to a copy. Existing atom indices,
    # coordinates, charges and bonding are retained; this does not predict pH states.
    ligand_mol = Chem.AddHs(ligand_mol, addCoords=True)
    preparation = {
        "method": "rdkit_addhs_addcoords_v1", "protonation_state": "preserved",
        "original_atom_count": original_atom_count,
        "analysis_atom_count": ligand_mol.GetNumAtoms(),
        "added_hydrogen_count": ligand_mol.GetNumAtoms() - original_atom_count,
    }
    ligand = plf.Molecule(ligand_mol)
    protein = plf.Molecule(protein_mol)
    fingerprint = plf.Fingerprint(interactions=interactions, count=True)
    result = fingerprint.generate(ligand, protein, metadata=True)
    records = []
    relevant_ligand_atoms: dict[int, dict] = {}
    relevant_protein_atoms: dict[int, dict] = {}
    for pair, kinds in result.items():
        ligand_residue, protein_residue = pair
        for interaction, occurrences in kinds.items():
            for occurrence in occurrences:
                ligand_atom_ids = _interaction_parent_indices(occurrence, "ligand")
                protein_atom_ids = _interaction_parent_indices(occurrence, "protein")
                crem_atom_ids = (
                    [mapped_atoms.get(atom_id) for atom_id in ligand_atom_ids]
                    if mapping["status"] in {"exact", "symmetry_equivalent"} else None
                )
                for position, atom_id in enumerate(ligand_atom_ids):
                    if atom_id not in relevant_ligand_atoms:
                        relevant_ligand_atoms[atom_id] = _interaction_atom_record(
                            ligand_mol, atom_id, ligand=True,
                            crem_atom_id=None if crem_atom_ids is None else crem_atom_ids[position],
                            original_atom_count=original_atom_count,
                        )
                for atom_id in protein_atom_ids:
                    if atom_id not in relevant_protein_atoms:
                        relevant_protein_atoms[atom_id] = _interaction_atom_record(
                            protein_mol, atom_id, ligand=False,
                        )
                records.append({
                    "ligand_residue": str(ligand_residue), "protein_residue": str(protein_residue),
                    "interaction": interaction, "metadata": _jsonable(occurrence),
                    "ligand_analysis_atom_ids": ligand_atom_ids,
                    "ligand_pose_atom_ids": [i if i < original_atom_count else None
                                             for i in ligand_atom_ids],
                    "protein_atom_ids": protein_atom_ids,
                    "crem_atom_ids": crem_atom_ids,
                })
    provenance = dependency_provenance(("prolif",))["prolif"]
    return {
        "mol_id": mol_id, "smiles": row["smi"],
        "prolif_version": importlib.metadata.version("prolif"),
        "prolif_provenance": provenance, "crem_atom_mapping": mapping,
        "ligand_preparation": preparation,
        "relevant_ligand_atoms": [relevant_ligand_atoms[key]
                                  for key in sorted(relevant_ligand_atoms)],
        "relevant_protein_atoms": [relevant_protein_atoms[key]
                                   for key in sorted(relevant_protein_atoms)],
        "interactions": records,
    }


def compact_interaction_result(result: dict) -> tuple[dict, dict]:
    """Split a ProLIF calculation into a compact summary and stable raw archive."""
    occurrences = sorted(
        result["interactions"],
        key=lambda item: (
            item["protein_residue"], item["interaction"], item["ligand_residue"],
            json.dumps(item, sort_keys=True, separators=(",", ":")),
        ),
    )
    type_counts = Counter(item["interaction"] for item in occurrences)
    residues = {item["protein_residue"] for item in occurrences}
    mapping = result["crem_atom_mapping"]
    summary = {
        "mol_id": result["mol_id"],
        "mapping_status": mapping["status"],
        "mapped_heavy_atom_count": len(mapping["atoms"]),
        "total_occurrence_count": len(occurrences),
        "unique_interacting_residue_count": len(residues),
        "counts_by_interaction_type": {
            name: type_counts[name] for name in sorted(type_counts)
        },
        "prolif_version": result["prolif_version"],
        "prolif_provenance": result["prolif_provenance"],
    }
    archive = {
        "schema_version": 3 if "ligand_preparation" in result else 2,
        "mol_id": result["mol_id"],
        "smiles": result["smiles"],
        "prolif_version": result["prolif_version"],
        "prolif_provenance": result["prolif_provenance"],
        "crem_atom_mapping": mapping,
        "mapping_sha256": hashlib.sha256(json.dumps(
            mapping, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
            allow_nan=False,
        ).encode()).hexdigest(),
        "relevant_ligand_atoms": result["relevant_ligand_atoms"],
        "relevant_protein_atoms": result["relevant_protein_atoms"],
        "occurrences": occurrences,
    }
    if "ligand_preparation" in result:
        archive["ligand_preparation"] = result["ligand_preparation"]
        summary["ligand_preparation"] = result["ligand_preparation"]
    return summary, archive
