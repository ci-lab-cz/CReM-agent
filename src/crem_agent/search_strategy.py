"""Configuration and input validation for optional search phases."""

from decimal import Decimal
import json

from .errors import ConfigurationError, InvalidArgumentsError


PHASES = ("EXPLORATION", "EXPLOITATION")


def normalize_search_strategy(value: object = None) -> dict:
    if value is None:
        value = {}
    if not isinstance(value, dict) or value.keys() - {"mode", "exploration_fraction", "transformation_potential"}:
        raise ConfigurationError("search_strategy must be an object with recognized keys")
    mode = value.get("mode", "original")
    if mode not in ("original", "auto", "scheduled"):
        raise ConfigurationError("search_strategy.mode must be original, auto, or scheduled")
    enabled = value.get("transformation_potential", False)
    if type(enabled) is not bool:
        raise ConfigurationError("search_strategy.transformation_potential must be a boolean")
    normalized = {"mode": mode, "transformation_potential": enabled}
    if mode == "scheduled":
        fraction = value.get("exploration_fraction")
        if type(fraction) not in (int, float) or not 0 <= fraction <= 1:
            raise ConfigurationError("scheduled search_strategy requires exploration_fraction between 0 and 1")
        normalized["exploration_fraction"] = float(fraction)
    elif "exploration_fraction" in value:
        raise ConfigurationError("exploration_fraction applies only to scheduled mode")
    return normalized


def scheduled_boundary(strategy: dict, maximum: int) -> int | None:
    if strategy["mode"] != "scheduled":
        return None
    fraction = Decimal(str(strategy["exploration_fraction"]))
    numerator, denominator = fraction.as_integer_ratio()
    return (maximum * numerator) // denominator


def scheduled_phase(boundary: int, successful: int) -> str:
    return "EXPLORATION" if successful < boundary else "EXPLOITATION"


def validate_phase_decision(value: object) -> dict:
    """Validate a short rationale and compact typed evidence for one decision."""
    if not isinstance(value, dict) or value.keys() - {"phase", "reason", "evidence"}:
        raise InvalidArgumentsError("phase_decision requires reason, with optional phase and evidence")
    phase = value.get("phase")
    if "phase" in value and phase not in PHASES:
        raise InvalidArgumentsError("phase_decision.phase must be EXPLORATION or EXPLOITATION")
    reason = value.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise InvalidArgumentsError("phase_decision.reason must be a nonblank string")
    evidence = value.get("evidence", [])
    if not isinstance(evidence, list) or len(evidence) > 8 or any(not isinstance(item, dict) for item in evidence):
        raise InvalidArgumentsError("phase_decision.evidence must be an array of at most 8 objects")
    try:
        reason_size = len(reason.encode("utf-8"))
        evidence_size = len(json.dumps(evidence, allow_nan=False, ensure_ascii=False,
                                       sort_keys=True, separators=(",", ":")).encode("utf-8"))
    except (TypeError, ValueError, RecursionError) as exc:
        raise InvalidArgumentsError("phase_decision must contain valid finite JSON") from exc
    if reason_size > 1024 or evidence_size > 3072:
        raise InvalidArgumentsError("phase_decision exceeds the reason or evidence size limit")
    return {"phase": phase, "reason": reason.strip(), "evidence": evidence}
