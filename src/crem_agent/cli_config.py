"""Translate trusted run-settings YAML into the existing CLI argument schema."""
import argparse
import json
import math
import os
import stat
import sys
from pathlib import Path

from .cli_support import CLIError, StructuredArgumentParser, parse_json_object


def parse_run_args(parser, argv=None):
    arguments = list(sys.argv[1:] if argv is None else argv)
    if not arguments or arguments[0] not in {"initialize_run", "isolated-run"}:
        return parser.parse_args(arguments)
    probe = StructuredArgumentParser(add_help=False, allow_abbrev=False)
    probe.add_argument("--config", type=Path)
    config, _ = probe.parse_known_args(arguments[1:])
    if config.config is None:
        return parser.parse_args(arguments)
    try:
        import yaml
    except ImportError as exc:
        raise CLIError("InvalidArguments", "YAML run settings require PyYAML (included in the docking extra)") from exc

    class Loader(yaml.SafeLoader):
        def construct_mapping(self, node, deep=False):
            result = {}
            for key, value in self.construct_pairs(node, deep=deep):
                if not isinstance(key, str) or key in result:
                    raise CLIError("InvalidArguments", "YAML settings require unique string keys")
                result[key] = value
            return result

    path = config.config.expanduser().resolve()
    descriptor = None
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0))
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise CLIError("InvalidArguments", "YAML run settings must be a regular file")
        with os.fdopen(descriptor, "rb") as stream:
            descriptor = None
            content = stream.read(1024 * 1024 + 1)
        if len(content) > 1024 * 1024:
            raise CLIError("InvalidArguments", "YAML run settings exceed 1 MiB")
        values = yaml.load(content, Loader=Loader)
    except (OSError, UnicodeError, RecursionError, yaml.YAMLError) as exc:
        raise CLIError("InvalidArguments", "cannot read or parse YAML run settings") from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)
    if not isinstance(values, dict):
        raise CLIError("InvalidArguments", "YAML run settings must be a mapping")

    subparsers = next(action for action in parser._actions if isinstance(action, argparse._SubParsersAction))
    command = subparsers.choices[arguments[0]]
    options = {option: action for action in command._actions for option in action.option_strings}
    explicit = set()
    for argument in arguments[1:]:
        name = argument.split("=", 1)[0]
        if name in options:
            explicit.add(options[name].dest)
        elif name.startswith("--"):
            matches = {action.dest for option, action in options.items() if option.startswith(name)}
            if len(matches) == 1:
                explicit.update(matches)
    keys = {}
    for option, action in options.items():
        if option.startswith("--") and action.dest not in {"config", "help"}:
            keys[option[2:].replace("-", "_")] = (action, option)
            keys.setdefault(action.dest, (action, option))
    defaults = []
    seen = set()
    for key, value in values.items():
        if key not in keys:
            raise CLIError("InvalidArguments", f"unknown YAML run setting: {key}")
        action, option = keys[key]
        if action.dest in seen:
            raise CLIError("InvalidArguments", f"duplicate YAML setting aliases for {action.dest}")
        seen.add(action.dest)
        if action.nargs == 0:
            if not isinstance(value, bool):
                raise CLIError("InvalidArguments", f"YAML {key} must be boolean")
            tokens = [option] if value else []
        else:
            items = value if isinstance(action, argparse._AppendAction) else [value]
            if not isinstance(items, list):
                raise CLIError("InvalidArguments", f"YAML {key} must be a list")
            tokens = []
            for item in items:
                if action.type is parse_json_object:
                    if not isinstance(item, dict):
                        raise CLIError("InvalidArguments", f"YAML {key} must be a mapping")
                    try:
                        item = json.dumps(item, allow_nan=False)
                    except (TypeError, ValueError, RecursionError) as exc:
                        raise CLIError("InvalidArguments", f"invalid YAML {key} mapping") from exc
                elif action.type in (int, float):
                    valid = isinstance(item, int) if action.type is int else isinstance(item, (int, float))
                    if isinstance(item, bool) or not valid or (isinstance(item, float) and not math.isfinite(item)):
                        raise CLIError("InvalidArguments", f"invalid numeric YAML setting: {key}")
                elif not isinstance(item, str):
                    raise CLIError("InvalidArguments", f"YAML {key} must be a string")
                if action.dest == "input":
                    name, separator, source = item.partition("=")
                    if not separator or not name or not source:
                        raise CLIError("InvalidArguments", "YAML input entries must use LOGICAL_NAME=PATH")
                    item = f"{name}={_relative_path(source, path.parent)}"
                elif action.type is Path or (action.dest == "protonation" and item.endswith(".sif")):
                    item = str(_relative_path(item, path.parent))
                tokens.extend((option, str(item)))
        if action.dest not in explicit:
            defaults.extend(tokens)
    return parser.parse_args([arguments[0], *defaults, *arguments[1:]])


def _relative_path(value, directory):
    path = Path(value).expanduser()
    return (path if path.is_absolute() else directory / path).resolve()
