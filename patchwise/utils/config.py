# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause

from platformdirs import user_config_dir
from patchwise import PACKAGE_PATH
from pathlib import Path
from typing import Any, Dict, Iterator, Sequence, Tuple, cast
import shutil
import yaml

CONFIG_DIR = Path(user_config_dir())
DEFAULT_CONFIG_PATH = PACKAGE_PATH / "default_config.yaml"
USER_CONFIG_PATH = CONFIG_DIR / "patchwise_config.yaml"

CHOICES: Dict[Tuple[str, ...], Tuple[Any, ...]] = {
    ("log_level",): ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"),
    ("ai", "output_format"): ("inline", "gerrit"),
    ("mail", "send_mode"): (0, 1, 2),
}


def read_from_config(path: Path) -> Dict[str, Any]:
    with open(path, "r") as file:
        config_dict = yaml.safe_load(file)

    if config_dict is None:
        return {}

    if not isinstance(config_dict, dict):
        raise ValueError(f"Config must be a dictionary, got {type(config_dict)}")

    return cast(Dict[str, Any], config_dict)


def _merge_overrides(base: Dict[str, Any], overrides: Dict[str, Any]) -> Dict[str, Any]:
    """Return ``base`` with ``overrides`` layered on top, recursing into nested dicts."""
    merged = dict(base)
    for key, value in overrides.items():
        if value is None:
            continue
        if key in merged and isinstance(merged[key], dict) and isinstance(value, dict):
            merged[key] = _merge_overrides(merged[key], value)
        else:
            merged[key] = value
    return merged


def parse_config() -> Dict[str, Any]:
    """
    Parses both user and default configuration files and returns the union of the two with user taking precedence.
    """
    default_options = read_from_config(DEFAULT_CONFIG_PATH)
    try:
        user_options = read_from_config(USER_CONFIG_PATH)
    except FileNotFoundError:
        user_options: Dict[str, Any] = {}

    if not user_options:
        return default_options

    return _merge_overrides(default_options, user_options)


def redis_address() -> Tuple[str, int]:
    """Return the ts-cache Redis (host, port) from `indexing.cache`."""
    cache = parse_config()["indexing"]["cache"]
    return cache["host"], cache["port"]


# Validation. Each check yields one message per invalid option and goes on, so
# that every error is reported at once. A message starts with its option and
# quotes only choices and names, never other values, since one may be an API key.

_TYPE_NAMES = {bool: "true or false", int: "an integer", str: "a string"}


def _type_name(value: Any) -> str:
    return type(value).__name__


def _option_errors(path: Tuple[str, ...], value: Any, default: Any) -> Iterator[str]:
    """Errors where `value` breaks the type or CHOICES of its shipped `default`."""
    name = ".".join(path)
    if isinstance(default, dict):
        if not isinstance(value, dict):
            yield f"{name} must be a dictionary, not {_type_name(value)}"
            return
        for key, default_value in default.items():
            yield from _option_errors(path + (key,), value[key], default_value)
    elif isinstance(default, list):
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            yield f"{name} must be a list of strings"
    elif type(value) is not type(default):
        yield f"{name} must be {_TYPE_NAMES[type(default)]}, not {_type_name(value)}"
    elif path in CHOICES and value not in CHOICES[path]:
        yield f"{name} must be one of {list(CHOICES[path])}, not {value!r}"


def _string_errors(path: str, value: Any, required: bool = False) -> Iterator[str]:
    if value is not None and not isinstance(value, str):
        yield f"{path} must be a string, not {_type_name(value)}"
    elif required and not (value or "").strip():
        yield f"{path} is required"


def _headers_errors(path: str, headers: Any) -> Iterator[str]:
    """Errors unless `headers` maps header names to strings."""
    if not isinstance(headers, dict):
        yield f"{path} must be a dictionary, not {_type_name(headers)}"
        return
    for header, value in headers.items():
        if not isinstance(value, str):
            yield f"{path}.{header} must be a string, not {_type_name(value)}"


def _entry_errors(path: str, entry: Any, fields: Sequence[str]) -> Iterator[str]:
    """Errors unless the `path` entry is a dictionary of only `fields`."""
    if not isinstance(entry, dict):
        yield f"{path} must be a dictionary, not {_type_name(entry)}"
        return
    unknown = sorted(str(key) for key in entry.keys() - set(fields))
    if unknown:
        yield f"{path} has unknown option(s) {unknown}; expected any of {list(fields)}"


def _deprecated_list_errors(path: str, entry: Any) -> Iterator[str]:
    fields = ("replacement", "message")
    yield from _entry_errors(path, entry, fields)
    if isinstance(entry, dict):
        for field in fields:
            value = entry.get(field)
            yield from _string_errors(f"{path}.{field}", value, required=True)


def _dict_at(config: Dict[str, Any], *path: str) -> Dict[str, Any]:
    """The dictionary at `path`, or {} if it, or one it is in, isn't one: an
    error _option_errors reports."""
    value: Any = config
    for key in path:
        value = value.get(key) if isinstance(value, dict) else None
    return value if isinstance(value, dict) else {}


def _config_errors(config: Dict[str, Any]) -> Iterator[str]:
    for key, default in read_from_config(DEFAULT_CONFIG_PATH).items():
        yield from _option_errors((key,), config[key], default)

    # The entries of the options whose defaults are empty.
    headers = _dict_at(config, "ai", "extra_headers")
    yield from _headers_errors("ai.extra_headers", headers)

    for address, entry in _dict_at(config, "mail", "deprecated_lists").items():
        yield from _deprecated_list_errors(f"mail.deprecated_lists.{address}", entry)


def validate_config() -> None:
    """Raise ValueError listing every invalid option, one per line."""
    errors = list(_config_errors(parse_config()))
    if errors:
        raise ValueError("\n".join(errors))


def update_user_config(key_path: Sequence[str], value: Any) -> None:
    """
    Sets a single (possibly nested) key in user_config.yaml to ``value``, leaving every
    other key untouched. ``key_path`` is walked/created one level at a time, e.g.
    ``("mail", "imap", "ssl")``.
    """
    if not USER_CONFIG_PATH.exists():
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        shutil.copy(DEFAULT_CONFIG_PATH, USER_CONFIG_PATH)

    user_options = read_from_config(USER_CONFIG_PATH)

    node = user_options
    for key in key_path[:-1]:
        if not isinstance(node.get(key), dict):
            node[key] = {}
        node = node[key]
    node[key_path[-1]] = value

    with open(USER_CONFIG_PATH, "w") as file:
        yaml.dump(user_options, file)


def _delete_at_path(tree: Dict[str, Any], key_path: Sequence[str]) -> None:
    if not key_path:
        tree.clear()
        return
    node = tree
    for key in key_path[:-1]:
        if not isinstance(node.get(key), dict):
            return
        node = node[key]
    node.pop(key_path[-1], None)


def reset_user_config(key_path: Sequence[str]) -> None:
    """
    Removes any override at ``key_path`` from user_config.yaml, so ``parse_config()``
    falls back to the shipped default there. An empty ``key_path`` wipes the whole
    file. A no-op if the user config file doesn't exist yet.
    """
    if not USER_CONFIG_PATH.exists():
        return

    user_options = read_from_config(USER_CONFIG_PATH)
    _delete_at_path(user_options, key_path)

    with open(USER_CONFIG_PATH, "w") as file:
        yaml.dump(user_options, file)
