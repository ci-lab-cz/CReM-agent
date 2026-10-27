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
# These upstream parameters already use sequences as one range value.
_RANGE_PARAMETERS = {"dist", "ring_size"}


def parameter_choices(name: str, value):
    if isinstance(value, dict):
        if set(value) == {"range"}:
            return None
        if set(value) != {"choices"} or not isinstance(value["choices"], list):
            raise ConfigurationError(f"CReM {name} rule must contain only a choices list or range")
        choices = value["choices"]
    elif isinstance(value, list) and name not in _RANGE_PARAMETERS:
        choices = value
    else:
        return None
    if not choices:
        raise ConfigurationError(f"CReM {name} choices must not be empty")
    return choices


def validate_parameters(policy: dict, *, check_defaults: bool = False, allow_choices: bool = True) -> None:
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
        value_options = {}
        for name, rule in parameters.items():
            if name in CONTROLLED:
                raise ConfigurationError(f"CReM parameters cannot override deterministic controls: {name}")
            # Upstream accepts fragment-property filters via **kwargs and checks
            # their names against the actual DB schema. Do not restrict that API
            # to parameters explicitly present in the Python signature.
            default = allowed[name].default if name in allowed else inspect.Parameter.empty
            choices = parameter_choices(name, rule)
            if choices is not None and not allow_choices:
                raise ConfigurationError(f"CReM {operation}.{name} requires one concrete value")
            value_options[name] = choices if choices is not None else [rule]
            for value in value_options[name]:
                if default is inspect.Parameter.empty:
                    if isinstance(value, dict) and set(value) == {"range"}:
                        bounds = value["range"]
                        valid = (isinstance(bounds, list) and len(bounds) == 2
                                 and all(isinstance(item, (int, float, str)) and not isinstance(item, bool)
                                         for item in bounds)
                                 and (all(isinstance(item, (int, float)) for item in bounds)
                                      or all(isinstance(item, str) for item in bounds))
                                 and bounds[0] <= bounds[1])
                    else:
                        valid = value is None or isinstance(value, (bool, int, float, str))
                elif isinstance(default, bool):
                    valid = isinstance(value, bool)
                elif isinstance(default, int) and not name.endswith("_rel_size"):
                    valid = isinstance(value, int) and not isinstance(value, bool)
                elif isinstance(default, float) or name.endswith("_rel_size"):
                    valid = isinstance(value, (int, float)) and not isinstance(value, bool)
                elif name == "replace_cycles":
                    valid = isinstance(value, (bool, str))
                elif isinstance(default, str):
                    valid = isinstance(value, str)
                elif name in _RANGE_PARAMETERS:
                    valid = (value is None
                             or (isinstance(value, int) and not isinstance(value, bool))
                             or (isinstance(value, (list, tuple)) and len(value) == 2
                                 and all(isinstance(item, int) and not isinstance(item, bool) for item in value)
                                 and value[0] <= value[1]))
                else:
                    valid = not isinstance(value, dict)
                if not valid:
                    raise ConfigurationError(f"invalid type for CReM {operation}.{name}")
                if name == "replace_cycles":
                    try:
                        crem._normalize_replace_cycles(value)
                    except ValueError as exc:
                        raise ConfigurationError(str(exc)) from exc
                if name in allowed and name in {"min_atoms", "max_atoms", "min_size", "max_size", "min_freq"} and value < 0:
                    raise ConfigurationError(f"CReM {operation}.{name} must be non-negative")
        for minimum, maximum in (("min_atoms", "max_atoms"), ("min_size", "max_size"),
                                 ("min_rel_size", "max_rel_size"), ("min_inc", "max_inc")):
            if not check_defaults and (minimum not in parameters or maximum not in parameters):
                continue
            low = value_options.get(minimum, [signature.parameters[minimum].default]
                                    if minimum in signature.parameters else [None])
            high = value_options.get(maximum, [signature.parameters[maximum].default]
                                     if maximum in signature.parameters else [None])
            low = min(low) if all(isinstance(value, (int, float)) for value in low) else None
            high = max(high) if all(isinstance(value, (int, float)) for value in high) else None
            if isinstance(low, (int, float)) and isinstance(high, (int, float)) and low > high:
                raise ConfigurationError(f"CReM {operation}.{minimum} cannot exceed {maximum}")


def validate_radii(minimum: int, maximum: int) -> None:
    if (any(isinstance(value, bool) or not isinstance(value, int) for value in (minimum, maximum))
            or not 1 <= minimum <= maximum <= 5):
        raise ConfigurationError("CReM radii must satisfy 1 <= radius_min <= radius_max <= 5; no fallback is performed")
