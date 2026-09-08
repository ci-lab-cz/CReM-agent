from __future__ import annotations

import math
import re
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from .errors import ConfigurationError


_BOX_KEYS = tuple(f"{kind}_{axis}" for kind in ("center", "size") for axis in "xyz")
_BOX_LINE = re.compile(
    r"^\s*(center_[xyz]|size_[xyz])\s*=\s*"
    r"([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?)\s*(?:#.*)?$"
)


def _parse_box_file(path: Path) -> dict[str, float] | None:
    values = {}
    try:
        lines = path.read_text(encoding="utf-8", errors="strict").splitlines()
    except (OSError, UnicodeError):
        return None
    for line in lines:
        match = _BOX_LINE.fullmatch(line)
        if match:
            values[match.group(1)] = float(match.group(2))
    if set(values) != set(_BOX_KEYS):
        return None
    if not all(math.isfinite(value) for value in values.values()):
        return None
    if any(values[f"size_{axis}"] <= 0 for axis in "xyz"):
        return None
    return values


def _archived_docking_box(docking_config: Path, inputs_root: Path) -> dict[str, float] | None:
    try:
        import yaml

        config = yaml.safe_load(docking_config.read_text(encoding="utf-8")) or {}
    except Exception:
        return None
    if not isinstance(config, dict):
        return None
    direct = {key: config.get(key) for key in _BOX_KEYS}
    if all(
        isinstance(value, (int, float)) and not isinstance(value, bool)
        for value in direct.values()
    ):
        values = {key: float(value) for key, value in direct.items()}
        if (
            all(math.isfinite(value) for value in values.values())
            and all(values[f"size_{axis}"] > 0 for axis in "xyz")
        ):
            return values
    setup = config.get("protein_setup")
    if not isinstance(setup, str) or not setup:
        return None
    setup_path = Path(setup)
    setup_path = (
        setup_path if setup_path.is_absolute() else docking_config.parent / setup_path
    )
    try:
        resolved = setup_path.resolve(strict=True)
        root = inputs_root.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if not resolved.is_relative_to(root) or not resolved.is_file():
        return None
    return _parse_box_file(resolved)


def create_active_site_input(
    protein_h: Path | None,
    docking_config: Path | None,
    inputs_root: Path,
    destination: Path,
    margin_angstrom: float,
) -> dict:
    """Create a whole-residue PDB view around the immutable docking box."""
    if (
        isinstance(margin_angstrom, bool)
        or not isinstance(margin_angstrom, (int, float))
        or not math.isfinite(margin_angstrom)
        or not 0 <= margin_angstrom <= 50
    ):
        raise ConfigurationError("active-site margin must be between 0 and 50 angstrom")
    base = {
        "margin_angstrom": float(margin_angstrom),
        "selection_policy": "whole_residue_if_any_atom_inside_expanded_axis_aligned_box",
    }
    if protein_h is None:
        return {**base, "status": "SKIPPED", "reason": "protein_h_not_supplied"}
    if docking_config is None:
        return {**base, "status": "SKIPPED", "reason": "docking_config_not_supplied"}
    box = _archived_docking_box(docking_config, inputs_root)
    if box is None:
        return {**base, "status": "SKIPPED", "reason": "docking_box_unavailable"}
    try:
        import MDAnalysis as mda
    except ImportError as exc:
        raise ConfigurationError(
            "MDAnalysis is required to derive active_site.pdb"
        ) from exc
    try:
        universe = mda.Universe(str(protein_h))
    except Exception as exc:
        raise ConfigurationError(
            "MDAnalysis could not read protein_h.pdb for active-site extraction"
        ) from exc
    bounds = {}
    for axis in "xyz":
        half_extent = box[f"size_{axis}"] / 2.0 + margin_angstrom
        bounds[axis] = (
            box[f"center_{axis}"] - half_extent,
            box[f"center_{axis}"] + half_extent,
        )
    selection = " and ".join(
        f"prop {axis} >= {bounds[axis][0]:.17g} and prop {axis} <= {bounds[axis][1]:.17g}"
        for axis in "xyz"
    )
    try:
        inside = universe.select_atoms(selection)
    except Exception as exc:
        raise ConfigurationError("MDAnalysis active-site selection failed") from exc
    if len(inside) == 0:
        raise ConfigurationError("expanded docking box selects no protein_h.pdb residues")
    selected = inside.residues.atoms
    try:
        with mda.Writer(str(destination), n_atoms=len(selected), reindex=False) as writer:
            writer.write(selected)
    except Exception as exc:
        raise ConfigurationError("MDAnalysis could not write active_site.pdb") from exc
    destination.chmod(0o600)
    return {
        **base,
        "status": "CREATED",
        "source_logical_name": "protein_h.pdb",
        "sandbox_path": "/workspace/inputs/analysis/active_site.pdb",
        "box": box,
        "selected_atom_count": len(selected),
        "selected_residue_count": len(inside.residues),
        "generator": {
            "name": "MDAnalysis",
            "version": _mdanalysis_version(),
        },
    }


def _mdanalysis_version() -> str:
    try:
        return version("MDAnalysis")
    except PackageNotFoundError:  # pragma: no cover - import already succeeded above
        return "UNKNOWN"
