from __future__ import annotations

import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .errors import ConfigurationError
from .crem_parameters import validate_parameters, validate_radii


def validate_seed_inputs(input_seeds: Path | None, input_seed_smiles: Path | str | None) -> None:
    structure_input = input_seeds is not None and input_seeds.suffix.lower() in {".sdf", ".mol"}
    if structure_input and input_seed_smiles is None:
        raise ConfigurationError("SDF/MOL input seeds require --input-seed-smiles (YAML: input_seed_smiles)")
    if input_seed_smiles is not None and not structure_input and input_seeds is not None:
        if input_seeds.resolve() != Path(input_seed_smiles).resolve():
            raise ConfigurationError("SMILES seed input differs from input_seed_smiles")


def resolve_seed_inputs(config: RunConfig, input_seeds: Path | None = None) -> Path | None:
    if input_seeds is not None and config.seed_poses is not None and input_seeds.resolve() != config.seed_poses.resolve():
        raise ConfigurationError("seed_poses differs from the supplied seed input")
    source = input_seeds or config.seed_poses or config.input_seed_smiles
    validate_seed_inputs(source, config.input_seed_smiles)
    return source


@dataclass(frozen=True)
class PropertyLimits:
    mw: float = 450.0
    rtb: int = 5
    logp: float = 4.0
    tpsa: float = 120.0


@dataclass(frozen=True)
class RunConfig:
    output_db: Path
    crem_db: Path
    crem_set: str = "chembl33_sa25_noalerts"
    docking_backend: str = "qvina"
    docking_score_direction: str | None = None
    docking_config: Path | None = None
    receptor: Path | None = None
    protonation: str | None = None
    agent_model: str | None = None
    seed: int | None = None
    max_successful_dockings: int = 1000
    max_dock_batch: int = 20
    store_shortlist: int = 50
    top_n: int = 100
    min_top_scaffolds: int = 50
    max_ringless_fraction: float = 0.10
    radius_min: int = 3
    radius_max: int = 5
    crem_parameters: dict = field(default_factory=dict)
    n_seeds: int = 10
    seed_allowance: int | None = None
    initial_seed_target: int = 5
    ncpu: int = field(default_factory=lambda: len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1))
    max_path_steps: int | None = None
    compatible_query_timeout_seconds: float = 360.0
    compatible_query_memory_mb: int = 8192
    seed_query_timeout_seconds: float = 30.0
    seed_query_memory_mb: int = 8192
    seed_query_max_rows: int = 20000
    seed_query_max_offset: int = 1000
    session_rollover_every: int = 0
    limits: PropertyLimits = field(default_factory=PropertyLimits)
    agent_provider: str = "codex"
    input_seed_smiles: Path | None = None
    seed_poses: Path | None = None

    def validate(self) -> None:
        from .seed_queries import validate_limits
        validate_limits(self.seed_query_timeout_seconds, self.seed_query_memory_mb,
                        self.seed_query_max_rows, self.seed_query_max_offset)
        if self.seed_allowance is not None:
            if isinstance(self.seed_allowance, bool) or not isinstance(self.seed_allowance, int) or self.seed_allowance < 1:
                raise ConfigurationError('seed_allowance must be a positive integer or omitted')
            if isinstance(self.initial_seed_target, bool) or not isinstance(self.initial_seed_target, int) or not 1 <= self.initial_seed_target <= self.seed_allowance:
                raise ConfigurationError('initial_seed_target must be between 1 and seed_allowance')
        if self.seed_poses is not None:
            if self.seed_poses.suffix.lower() not in {".sdf", ".mol"} or not self.seed_poses.is_file():
                raise ConfigurationError("seed_poses must reference an existing SDF/MOL file")
            validate_seed_inputs(self.seed_poses, self.input_seed_smiles)
        if self.input_seed_smiles is not None:
            if not self.input_seed_smiles.is_file():
                raise ConfigurationError("input_seed_smiles file does not exist")
        if not self.crem_db.is_file():
            raise ConfigurationError(f"CReM DB does not exist: {self.crem_db}")
        if not self.crem_set or not self.crem_set.replace("_", "").isalnum():
            raise ConfigurationError("crem_set must contain only letters, digits, and underscores")
        if self.docking_config is not None and not self.docking_config.is_file():
            raise ConfigurationError(f"docking_config does not exist: {self.docking_config}")
        if self.receptor is not None and not self.receptor.is_file():
            raise ConfigurationError(f"receptor does not exist: {self.receptor}")
        if not (0 <= self.max_ringless_fraction <= 1):
            raise ConfigurationError("max_ringless_fraction must be between 0 and 1")
        for name in ("max_successful_dockings", "max_dock_batch", "top_n", "min_top_scaffolds", "n_seeds", "ncpu"):
            if getattr(self, name) <= 0:
                raise ConfigurationError(f"{name} must be positive")
        if self.store_shortlist < 0:
            raise ConfigurationError("store_shortlist must be non-negative")
        if self.min_top_scaffolds > self.top_n:
            raise ConfigurationError("min_top_scaffolds cannot exceed top_n")
        validate_radii(self.radius_min, self.radius_max)
        validate_parameters(self.crem_parameters)
        if self.max_path_steps is not None and self.max_path_steps <= 0:
            raise ConfigurationError("max_path_steps must be positive or omitted")
        if self.compatible_query_timeout_seconds <= 0:
            raise ConfigurationError("compatible_query_timeout_seconds must be positive")
        if self.compatible_query_memory_mb < 1024:
            raise ConfigurationError("compatible_query_memory_mb must be at least 1024")
        if self.session_rollover_every < 0:
            raise ConfigurationError("session_rollover_every must be non-negative")
        if self.docking_score_direction not in (None, "minimize", "maximize"):
            raise ConfigurationError("docking_score_direction must be minimize, maximize, or omitted")
        if self.agent_provider not in ("codex", "claude"):
            raise ConfigurationError("agent_provider must be codex or claude")

    def serializable(self) -> dict:
        value = asdict(self)
        for key in ("output_db", "crem_db", "docking_config", "receptor", "input_seed_smiles", "seed_poses"):
            value[key] = str(value[key]) if value[key] is not None else None
        return value
