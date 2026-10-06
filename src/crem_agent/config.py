from __future__ import annotations

import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .errors import ConfigurationError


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
    allow_agent_early_stop: bool = False
    max_dock_batch: int = 20
    store_shortlist: int = 50
    top_n: int = 100
    min_top_scaffolds: int = 50
    max_ringless_fraction: float = 0.10
    radius_min: int = 3
    radius_max: int = 5
    n_seeds: int = 10
    ncpu: int = field(default_factory=lambda: len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1))
    max_path_steps: int | None = None
    compatible_query_timeout_seconds: float = 360.0
    compatible_query_memory_mb: int = 8192
    session_rollover_every: int | None = None
    rollover_context_tokens: int | None = None
    limits: PropertyLimits = field(default_factory=PropertyLimits)
    agent_provider: str = "codex"
    agent_provider_config: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.session_rollover_every is None:
            object.__setattr__(self, "session_rollover_every", 0)
        if self.rollover_context_tokens is None:
            object.__setattr__(self, "rollover_context_tokens", 0)

    def validate(self) -> None:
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
        if (self.radius_min, self.radius_max) != (3, 5):
            raise ConfigurationError("this specification requires the fixed radius range 3..5")
        if self.max_path_steps is not None and self.max_path_steps <= 0:
            raise ConfigurationError("max_path_steps must be positive or omitted")
        if self.compatible_query_timeout_seconds <= 0:
            raise ConfigurationError("compatible_query_timeout_seconds must be positive")
        if self.compatible_query_memory_mb < 1024:
            raise ConfigurationError("compatible_query_memory_mb must be at least 1024")
        if self.session_rollover_every is None or self.session_rollover_every < 0:
            raise ConfigurationError("session_rollover_every must be non-negative")
        if (self.rollover_context_tokens is not None
                and (isinstance(self.rollover_context_tokens, bool)
                     or not isinstance(self.rollover_context_tokens, int)
                     or self.rollover_context_tokens < 0)):
            raise ConfigurationError("rollover_context_tokens must be non-negative or omitted")
        if self.docking_score_direction not in (None, "minimize", "maximize"):
            raise ConfigurationError("docking_score_direction must be minimize, maximize, or omitted")
        if self.agent_provider not in ("codex", "claude", "local"):
            raise ConfigurationError("agent_provider must be codex, claude, or local")
        if not isinstance(self.agent_provider_config, dict):
            raise ConfigurationError("agent_provider_config must be an object")
        if self.agent_provider != "local" and self.agent_provider_config:
            raise ConfigurationError("agent_provider_config is only valid for the local provider")
        if self.agent_provider == "local":
            from .local_provider import LocalProviderConfig

            local_config = dict(self.agent_provider_config)
            preflight = local_config.pop("structured_output_preflight", None)
            if preflight is not None:
                required = {"sampled_requests", "failed_requests", "failure_rate", "failure_categories"}
                if (not isinstance(preflight, dict) or set(preflight) != required
                        or not isinstance(preflight["sampled_requests"], int)
                        or preflight["sampled_requests"] <= 0
                        or not isinstance(preflight["failed_requests"], int)
                        or not 0 <= preflight["failed_requests"] <= preflight["sampled_requests"]
                        or not isinstance(preflight["failure_rate"], (int, float))
                        or preflight["failure_rate"] != preflight["failed_requests"] / preflight["sampled_requests"]
                        or not isinstance(preflight["failure_categories"], dict)
                        or any(not isinstance(category, str) or not isinstance(count, int)
                               or count <= 0
                               for category, count in preflight["failure_categories"].items())
                        or sum(preflight["failure_categories"].values())
                        != preflight["failed_requests"]):
                    raise ConfigurationError("local structured-output preflight provenance is invalid")
            if local_config.pop("tool_mode", "structured-command") != "structured-command":
                raise ConfigurationError("unsupported local provider tool mode")
            try:
                LocalProviderConfig(**local_config).validate()
            except TypeError as exc:
                raise ConfigurationError("local provider configuration has invalid fields") from exc

    def serializable(self) -> dict:
        value = asdict(self)
        for key in ("output_db", "crem_db", "docking_config", "receptor"):
            value[key] = str(value[key]) if value[key] is not None else None
        return value
