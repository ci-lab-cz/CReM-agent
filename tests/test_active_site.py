import json

import pytest

mda = pytest.importorskip("MDAnalysis")

from crem_agent.active_site import create_active_site_input
from crem_agent.errors import ConfigurationError


def _pdb_atom(record, serial, name, residue, chain, residue_number, x, y, z, element):
    return (
        f"{record:<6s}{serial:5d} {name:>4s} {residue:>3s} "
        f"{chain:1s}{residue_number:4d}    {x:8.3f}{y:8.3f}{z:8.3f}"
        f"  1.00 20.00          {element:>2s}\n"
    )


def _inputs(tmp_path):
    inputs = tmp_path / "inputs"
    analysis = inputs / "analysis"
    analysis.mkdir(parents=True)
    setup = inputs / "box.txt"
    setup.write_text(
        "size_x = 10\nsize_y = 10\nsize_z = 10\n"
        "center_x = 0\ncenter_y = 0\ncenter_z = 0\n"
    )
    config = inputs / "docking-config.yml"
    config.write_text("protein_setup: box.txt\n")
    protein = analysis / "protein_h.pdb"
    protein.write_text(
        _pdb_atom("ATOM", 1, "CA", "ALA", "A", 1, 6, 0, 0, "C")
        + _pdb_atom("ATOM", 2, "HB1", "ALA", "A", 1, 20, 0, 0, "H")
        + _pdb_atom("ATOM", 3, "CA", "GLY", "A", 2, 20, 0, 0, "C")
        + _pdb_atom("HETATM", 4, "ZN", "ZN", "A", 90, 0, 0, 0, "Zn")
    )
    return inputs, config, protein


def test_active_site_uses_margin_and_keeps_complete_residues_and_heteroatoms(tmp_path):
    inputs, config, protein = _inputs(tmp_path)
    output = inputs / "analysis" / "active_site.pdb"

    result = create_active_site_input(protein, config, inputs, output, 1.0)

    selected = mda.Universe(str(output)).atoms
    assert result["status"] == "CREATED"
    assert output.stat().st_mode & 0o777 == 0o600
    assert result["selected_atom_count"] == 3
    assert result["selected_residue_count"] == 2
    assert result["generator"]["name"] == "MDAnalysis"
    assert result["generator"]["version"] == mda.__version__
    assert selected.ids.tolist() == [1, 2, 4]
    assert selected.names.tolist() == ["CA", "HB1", "ZN"]
    assert selected.resids.tolist() == [1, 1, 90]
    assert selected.record_types.tolist() == ["ATOM", "ATOM", "HETATM"]
    # The complete ALA residue is retained, including its out-of-box hydrogen.
    assert selected.positions[1, 0] == pytest.approx(20.0)


def test_active_site_zero_margin_is_strict_grid_box(tmp_path):
    inputs, config, protein = _inputs(tmp_path)
    output = inputs / "analysis" / "active_site.pdb"

    result = create_active_site_input(protein, config, inputs, output, 0.0)

    assert result["selected_atom_count"] == 1
    selected = mda.Universe(str(output)).atoms
    assert selected.ids.tolist() == [4]
    assert selected.names.tolist() == ["ZN"]


def test_active_site_can_read_numeric_box_from_archived_yaml(tmp_path):
    inputs, config, protein = _inputs(tmp_path)
    config.write_text(json.dumps({
        "center_x": 0, "center_y": 0, "center_z": 0,
        "size_x": 10, "size_y": 10, "size_z": 10,
    }))

    result = create_active_site_input(
        protein, config, inputs, inputs / "analysis" / "active_site.pdb", 1.0
    )

    assert result["status"] == "CREATED"


@pytest.mark.parametrize(
    ("protein", "config", "reason"),
    [(None, "config", "protein_h_not_supplied"),
     ("protein", None, "docking_config_not_supplied")],
)
def test_active_site_records_missing_inputs_as_skipped(tmp_path, protein, config, reason):
    inputs, actual_config, actual_protein = _inputs(tmp_path)
    result = create_active_site_input(
        actual_protein if protein else None,
        actual_config if config else None,
        inputs,
        inputs / "analysis" / "active_site.pdb",
        5.0,
    )
    assert result["status"] == "SKIPPED"
    assert result["reason"] == reason


def test_active_site_records_unusable_box_as_skipped(tmp_path):
    inputs, config, protein = _inputs(tmp_path)
    config.write_text("protein_setup: missing.txt\n")

    result = create_active_site_input(
        protein, config, inputs, inputs / "analysis" / "active_site.pdb", 5.0
    )

    assert result["status"] == "SKIPPED"
    assert result["reason"] == "docking_box_unavailable"


@pytest.mark.parametrize("margin", [-1, 51, float("nan"), True])
def test_active_site_rejects_invalid_margin(tmp_path, margin):
    inputs, config, protein = _inputs(tmp_path)
    with pytest.raises(ConfigurationError, match="margin"):
        create_active_site_input(
            protein, config, inputs, inputs / "analysis" / "active_site.pdb", margin
        )
