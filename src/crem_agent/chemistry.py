from __future__ import annotations

from dataclasses import asdict, dataclass

from rdkit import Chem
from rdkit.Chem import QED
from rdkit.Chem.EnumerateStereoisomers import EnumerateStereoisomers, StereoEnumerationOptions
from rdkit.Chem.Crippen import MolLogP
from rdkit.Chem.Descriptors import MolWt
from rdkit.Chem.Scaffolds import MurckoScaffold
from rdkit.Chem.rdMolDescriptors import CalcFractionCSP3, CalcNumRotatableBonds, CalcTPSA

from .config import PropertyLimits
from .errors import ChemistryError


@dataclass(frozen=True)
class MolecularProperties:
    mw: float
    rtb: int
    logp: float
    tpsa: float
    qed: float
    scaffold: str
    fcsp3_bm: float

    def to_dict(self) -> dict:
        return asdict(self)


def mol_from_smiles(smiles: str) -> Chem.Mol:
    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        raise ChemistryError(f"invalid SMILES: {smiles}")
    try:
        Chem.SanitizeMol(mol)
    except Exception as exc:
        raise ChemistryError(f"RDKit sanitization failed for {smiles}: {exc}") from exc
    if len(Chem.GetMolFrags(mol)) != 1:
        raise ChemistryError("multi-component molecules are not accepted")
    return mol


def canonical_smiles(value: str | Chem.Mol) -> str:
    mol = mol_from_smiles(value) if isinstance(value, str) else Chem.Mol(value)
    return Chem.MolToSmiles(Chem.RemoveHs(mol), canonical=True, isomericSmiles=True)


def pose_heavy_atom_matches(smiles: str, pose: Chem.Mol, *, max_matches: int = 4097) -> tuple:
    """Map search atoms to supplied pose atoms, permitting charge/H changes only.

    Atom types, isotopes, radicals, bond orders, aromaticity and assigned stereo must
    agree. Multiple complete isomorphisms are retained to report symmetry honestly.
    """
    parent = mol_from_smiles(smiles)
    target = Chem.Mol(pose)
    if any(a.GetAtomicNum() == 1 and a.GetIsotope() for m in (parent, target) for a in m.GetAtoms()):
        return ()
    for atom in target.GetAtoms():
        atom.SetIntProp("_original_pose_index", atom.GetIdx())
    target = Chem.RemoveAllHs(target)
    if parent.GetNumAtoms() != target.GetNumAtoms() or parent.GetNumBonds() != target.GetNumBonds():
        return ()
    query = Chem.Mol(parent)
    for atom in query.GetAtoms():
        atom.SetFormalCharge(0)
        atom.SetNumExplicitHs(0)
    query.UpdatePropertyCache(strict=False)
    matches = target.GetSubstructMatches(query, uniquify=False, useChirality=True, maxMatches=max_matches)
    atom_key = lambda atom: (atom.GetAtomicNum(), atom.GetIsotope(), atom.GetNumRadicalElectrons(),
                             atom.GetIsAromatic(), atom.GetChiralTag() == Chem.ChiralType.CHI_UNSPECIFIED)
    valid = []
    for match in matches:
        if any(atom_key(parent.GetAtomWithIdx(i)) != atom_key(target.GetAtomWithIdx(j))
               for i, j in enumerate(match)):
            continue
        if any(target.GetBondBetweenAtoms(match[b.GetBeginAtomIdx()], match[b.GetEndAtomIdx()]).GetBondType()
               != b.GetBondType() for b in parent.GetBonds()):
            continue
        valid.append(tuple(target.GetAtomWithIdx(j).GetIntProp("_original_pose_index") for j in match))
    if len(matches) == max_matches:
        raise ChemistryError("supplied seed atom correspondence exceeds the symmetry limit")
    return tuple(sorted(valid))


def has_unassigned_stereo(value: str | Chem.Mol) -> bool:
    mol = mol_from_smiles(value) if isinstance(value, str) else Chem.Mol(value)
    return any(
        item.specified == Chem.StereoSpecified.Unspecified
        for item in Chem.FindPotentialStereo(mol)
    )


def sample_stereoisomer(value: str | Chem.Mol, seed: int) -> str:
    """Assign one reproducible random outcome without enumerating the stereo space."""
    mol = mol_from_smiles(value) if isinstance(value, str) else Chem.Mol(value)
    if not has_unassigned_stereo(mol):
        return canonical_smiles(mol)
    opts = StereoEnumerationOptions(
        tryEmbedding=False, maxIsomers=1, rand=int(seed) & 0x7FFFFFFF,
        unique=True, onlyUnassigned=True,
    )
    try:
        selected_mol = next(iter(EnumerateStereoisomers(mol, options=opts)))
    except (RuntimeError, StopIteration) as exc:
        raise ChemistryError("automatic stereoisomer sampling failed") from exc
    base = Chem.MolToSmiles(Chem.RemoveHs(mol), canonical=True, isomericSmiles=False)
    selected_base = Chem.MolToSmiles(Chem.RemoveHs(selected_mol), canonical=True, isomericSmiles=False)
    if base != selected_base:
        raise ChemistryError("sampled stereoisomer has different molecular connectivity")
    if has_unassigned_stereo(selected_mol):
        raise ChemistryError("automatic stereoisomer sampling left unassigned stereochemistry")
    if not selected_mol.HasSubstructMatch(mol, useChirality=True):
        raise ChemistryError("sampled stereoisomer conflicts with assigned input stereochemistry")
    return canonical_smiles(selected_mol)


def murcko_scaffold(mol: Chem.Mol) -> str:
    scaffold = MurckoScaffold.GetScaffoldForMol(Chem.RemoveHs(mol))
    return Chem.MolToSmiles(scaffold, canonical=True, isomericSmiles=True)


def properties(value: str | Chem.Mol) -> MolecularProperties:
    mol = mol_from_smiles(value) if isinstance(value, str) else Chem.Mol(value)
    scaffold = murcko_scaffold(mol)
    scaffold_mol = Chem.MolFromSmiles(scaffold) if scaffold else None
    return MolecularProperties(
        mw=round(MolWt(mol), 2),
        rtb=int(CalcNumRotatableBonds(Chem.RemoveHs(mol))),
        logp=round(MolLogP(mol), 2),
        tpsa=round(CalcTPSA(mol), 2),
        qed=round(QED.qed(mol), 3),
        scaffold=scaffold,
        fcsp3_bm=round(CalcFractionCSP3(scaffold_mol), 3) if scaffold_mol and scaffold_mol.GetNumAtoms() else 0.0,
    )


def filter_reasons(props: MolecularProperties, limits: PropertyLimits) -> list[str]:
    reasons = []
    if props.mw > limits.mw:
        reasons.append("MW")
    if props.rtb > limits.rtb:
        reasons.append("RTB")
    if props.logp > limits.logp:
        reasons.append("LOGP")
    if props.tpsa > limits.tpsa:
        reasons.append("TPSA")
    return reasons


def validate_final(value: str | Chem.Mol, limits: PropertyLimits) -> tuple[str, MolecularProperties]:
    smi = canonical_smiles(value)
    props = properties(smi)
    reasons = filter_reasons(props, limits)
    if reasons:
        raise ChemistryError(f"hard physicochemical filter failed: {','.join(reasons)}")
    return smi, props
