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


def stereoisomers(value: str | Chem.Mol, limit: int = 32) -> dict:
    """Enumerate stereoisomers for agent inspection without selecting one."""
    if not 1 <= limit <= 256:
        raise ChemistryError("stereoisomer limit must be between 1 and 256")
    mol = mol_from_smiles(value) if isinstance(value, str) else Chem.Mol(value)
    opts = StereoEnumerationOptions(tryEmbedding=False, maxIsomers=limit + 1, rand=0xF00D, unique=True)
    try:
        enumerated = tuple(EnumerateStereoisomers(mol, options=opts))
    except RuntimeError:
        for bond in mol.GetBonds():
            if bond.GetStereo() == Chem.BondStereo.STEREOANY:
                bond.SetStereo(Chem.BondStereo.STEREONONE)
        enumerated = tuple(EnumerateStereoisomers(mol, options=opts))
    values = [canonical_smiles(x) for x in enumerated]
    return {"stereoisomers": values[:limit], "returned": min(len(values), limit),
            "truncated": len(values) > limit, "limit": limit}


def select_stereoisomer(value: str | Chem.Mol, selected: str | None = None) -> str:
    """Accept the sole stereo outcome or validate an agent's explicit stereo choice."""
    mol = mol_from_smiles(value) if isinstance(value, str) else Chem.Mol(value)
    potential = [x for x in Chem.FindPotentialStereo(mol) if x.specified == Chem.StereoSpecified.Unspecified]
    if potential and selected is None:
        raise ChemistryError("unassigned stereochemistry requires an explicit agent-selected stereoisomer")
    if selected is None:
        return canonical_smiles(mol)
    selected_mol = mol_from_smiles(selected)
    base = Chem.MolToSmiles(Chem.RemoveHs(mol), canonical=True, isomericSmiles=False)
    selected_base = Chem.MolToSmiles(Chem.RemoveHs(selected_mol), canonical=True, isomericSmiles=False)
    if base != selected_base:
        raise ChemistryError("selected stereoisomer has different molecular connectivity")
    if any(x.specified == Chem.StereoSpecified.Unspecified for x in Chem.FindPotentialStereo(selected_mol)):
        raise ChemistryError("selected stereoisomer still has unassigned stereochemistry")
    if not selected_mol.HasSubstructMatch(mol, useChirality=True):
        raise ChemistryError("selected stereoisomer conflicts with assigned input stereochemistry")
    return canonical_smiles(selected_mol)


def select_deterministic_random_stereoisomer(
    value: str | Chem.Mol, seed: int, limit: int = 256
) -> tuple[str, dict]:
    """Select reproducibly from the complete bounded stereoisomer enumeration."""
    result = stereoisomers(value, limit=limit)
    if result["truncated"]:
        raise ChemistryError(
            f"deterministic random stereoisomer selection exceeds the {limit}-isomer safety limit"
        )
    choices = result["stereoisomers"]
    if not choices:
        raise ChemistryError("stereoisomer enumeration produced no structures")
    index = seed % len(choices)
    selected = choices[index]
    return selected, {
        "policy": "DETERMINISTIC_RANDOM",
        "seed": seed,
        "selected_index": index,
        "selected_smiles": selected,
        "enumerated_count": len(choices),
    }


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
