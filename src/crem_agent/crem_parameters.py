"""Validate run-owned CReM constraints without duplicating upstream defaults."""
import inspect
import json

from crem import crem

from .errors import ConfigurationError


OPERATIONS = {"grow": crem.grow_mol, "mutate": crem.mutate_mol,
              "link": crem.link_mols, "make_cycle": crem.make_cycle}
CONTROLLED = {
    "mol", "mol1", "mol2", "db_name", "radius", "set_names", "ncores",
    "filter_func", "sample_func", "seed", "return_rxn", "return_rxn_freq",
    "return_mol", "replace_ids", "replace_ids_1", "replace_ids_2", "protected_ids",
    "protected_ids_1", "protected_ids_2", "max_replacements",
}


def validate_parameters(policy: dict, *, check_defaults: bool = False) -> None:
    if not isinstance(policy, dict) or any(op not in OPERATIONS for op in policy):
        raise ConfigurationError("crem_parameters must map grow/mutate/link/make_cycle to parameter objects")
    try:
        json.dumps(policy, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ConfigurationError("CReM parameters must contain finite JSON values") from exc
    for operation, parameters in policy.items():
        if not isinstance(parameters, dict):
            raise ConfigurationError(f"CReM {operation} parameters must be an object")
        signature = inspect.signature(OPERATIONS[operation])
        allowed = {name: param for name, param in signature.parameters.items()
                   if name not in CONTROLLED and param.kind not in (
                       inspect.Parameter.VAR_KEYWORD, inspect.Parameter.VAR_POSITIONAL)}
        for name, value in parameters.items():
            if name in CONTROLLED:
                raise ConfigurationError(f"CReM parameters cannot override deterministic controls: {name}")
            if name not in allowed:
                raise ConfigurationError(
                    f"unsupported or controlled CReM {operation} parameter: {name}; "
                    f"allowed: {', '.join(sorted(allowed))}"
                )
            default = allowed[name].default
            if isinstance(default, bool):
                valid = isinstance(value, bool)
            elif isinstance(default, int) and not name.endswith("_rel_size"):
                valid = isinstance(value, int) and not isinstance(value, bool)
            elif isinstance(default, float) or name.endswith("_rel_size"):
                valid = isinstance(value, (int, float)) and not isinstance(value, bool)
            else:
                valid = True
            if not valid:
                raise ConfigurationError(f"invalid type for CReM {operation}.{name}")
        for minimum, maximum in (("min_atoms", "max_atoms"), ("min_size", "max_size"),
                                 ("min_rel_size", "max_rel_size"), ("min_inc", "max_inc")):
            if not check_defaults and (minimum not in parameters or maximum not in parameters):
                continue
            low = parameters.get(minimum, signature.parameters.get(minimum))
            high = parameters.get(maximum, signature.parameters.get(maximum))
            low = low.default if isinstance(low, inspect.Parameter) else low
            high = high.default if isinstance(high, inspect.Parameter) else high
            if isinstance(low, (int, float)) and isinstance(high, (int, float)) and low > high:
                raise ConfigurationError(f"CReM {operation}.{minimum} cannot exceed {maximum}")
        for name in ("min_atoms", "max_atoms", "min_size", "max_size", "min_freq"):
            if name in parameters and parameters[name] < 0:
                raise ConfigurationError(f"CReM {operation}.{name} must be non-negative")


def validate_radii(minimum: int, maximum: int) -> None:
    if (any(isinstance(value, bool) or not isinstance(value, int) for value in (minimum, maximum))
            or not 1 <= minimum <= maximum <= 5):
        raise ConfigurationError("CReM radii must satisfy 1 <= radius_min <= radius_max <= 5; no fallback is performed")
