import pytest
from rdkit import Chem

from crem_agent.chemistry import (MolecularProperties, canonical_smiles, filter_reasons,
                                  murcko_scaffold, properties,
                                  select_deterministic_random_stereoisomer,
                                  select_stereoisomer, stereoisomers, validate_final)
from crem_agent.config import PropertyLimits
from crem_agent.errors import ChemistryError


def test_canonicalization_is_stable():
    assert canonical_smiles("OCC") == canonical_smiles("CCO")


def test_invalid_structure_rejected():
    with pytest.raises(ChemistryError):
        canonical_smiles("not-smiles")


def test_multicomponent_structure_rejected():
    with pytest.raises(ChemistryError):
        canonical_smiles("CC.O")


@pytest.mark.parametrize("field,value,reason", [("mw", 450.01, "MW"), ("rtb", 6, "RTB"), ("logp", 4.01, "LOGP"), ("tpsa", 120.01, "TPSA")])
def test_each_hard_limit_rejected(field, value, reason):
    data = dict(mw=100, rtb=0, logp=1, tpsa=20, qed=.5, scaffold="", fcsp3_bm=0)
    data[field] = value
    assert filter_reasons(MolecularProperties(**data), PropertyLimits()) == [reason]


def test_boundary_values_are_accepted():
    p = MolecularProperties(450, 5, 4, 120, .5, "", 0)
    assert filter_reasons(p, PropertyLimits()) == []


def test_ringless_murcko_is_empty():
    assert murcko_scaffold(Chem.MolFromSmiles("CCCC")) == ""


def test_ring_scaffold_is_canonical():
    assert murcko_scaffold(Chem.MolFromSmiles("Cc1ccccc1O")) == "c1ccccc1"


def test_properties_match_crem_opt_rounding():
    p = properties("CCO")
    assert (p.mw, p.rtb, p.logp, p.tpsa, p.qed) == (46.07, 0, -0.0, 20.23, 0.407)


def test_valid_final_is_returned_canonicalized():
    smi, _ = validate_final("OCC", PropertyLimits())
    assert smi == "CCO"


def test_unassigned_stereo_requires_agent_selection():
    result = stereoisomers("CC(F)Cl")
    assert result["returned"] == 2 and not result["truncated"]
    with pytest.raises(ChemistryError, match="agent-selected"):
        select_stereoisomer("CC(F)Cl")
    assert select_stereoisomer("CC(F)Cl", result["stereoisomers"][1]) == result["stereoisomers"][1]


def test_deterministic_random_stereoisomer_selection_is_reproducible():
    first, first_record = select_deterministic_random_stereoisomer("CC(F)Cl", 17)
    repeated, repeated_record = select_deterministic_random_stereoisomer("CC(F)Cl", 17)
    assert first == repeated
    assert first_record == repeated_record
    assert first_record["policy"] == "DETERMINISTIC_RANDOM"
    assert first_record["enumerated_count"] == 2


def test_stereo_selection_cannot_change_connectivity_or_assigned_stereo():
    with pytest.raises(ChemistryError, match="different molecular connectivity"):
        select_stereoisomer("CC(F)Cl", "CCC(F)Cl")
    with pytest.raises(ChemistryError, match="conflicts"):
        select_stereoisomer("C[C@H](F)Cl", "C[C@@H](F)Cl")
