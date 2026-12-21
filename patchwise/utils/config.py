# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause

import os
import tempfile
from collections.abc import MutableMapping
from pathlib import Path
from typing import (
    Any,
    Dict,
    Iterator,
    NamedTuple,
    Optional,
    Sequence,
    Tuple,
    cast,
)

import yaml
from platformdirs import user_config_dir

from patchwise import PACKAGE_PATH

CONFIG_DIR = Path(user_config_dir())
DEFAULT_CONFIG_PATH = PACKAGE_PATH / "default_config.yaml"
USER_CONFIG_PATH = CONFIG_DIR / "patchwise_config.yaml"

CHOICES: Dict[Tuple[str, ...], Tuple[Any, ...]] = {
    ("log_level",): ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"),
    ("ai", "output_format"): ("inline", "gerrit"),
    ("mail", "send_mode"): (0, 1, 2),
}

MIN_VALUES: Dict[Tuple[str, ...], int] = {
    ("ai", "max_parallel_subagents"): 0,
}

# Each ReviewAgent's ROLE.
CODE_REVIEW_ROLES = (
    "subsystem_selector",
    "planner",
    "critic",
    "reviewer",
    "subagent",
    "fp_filter",
    "renderer",
)

MODEL_OPTIONS = tuple(("ai", "code_review", role) for role in CODE_REVIEW_ROLES) + (
    ("static_analysis", "Checkpatch", "ai_filter", "model"),
)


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


def is_default_config() -> bool:
    """Whether patchwise hasn't been configured yet."""
    return parse_config() == read_from_config(DEFAULT_CONFIG_PATH)


def redis_address() -> Tuple[str, int]:
    """Return the ts-cache Redis (host, port) from `indexing.cache`."""
    cache = parse_config()["indexing"]["cache"]
    return cache["host"], cache["port"]


class ProviderConfig(NamedTuple):
    """An `ai.providers` entry."""

    url: str
    api_key: Optional[str] = None
    extra_headers: Optional[Dict[str, str]] = None


class ModelConfig(NamedTuple):
    """An `ai.models` entry. Empty fields use ai.model, ai.provider and
    ai.reasoning_effort."""

    model: Optional[str] = None
    provider: Optional[ProviderConfig] = None
    reasoning_effort: Optional[str] = None


def _optional_string(entry: Dict[str, Any], field: str) -> Optional[str]:
    """The entry's `field`, stripped, or None if it is empty or missing."""
    return (entry.get(field) or "").strip() or None


def ai_providers() -> Dict[str, ProviderConfig]:
    """Return `ai.providers`: the providers the `ai.models` entries can name."""
    return {
        name: ProviderConfig(
            url=entry["url"].strip(),
            api_key=_optional_string(entry, "api_key"),
            extra_headers=entry.get("extra_headers") or None,
        )
        for name, entry in parse_config()["ai"]["providers"].items()
    }


def ai_models() -> Dict[str, ModelConfig]:
    """Return `ai.models`: the models the agents can pick, by name."""
    providers = ai_providers()
    models = {}
    for name, entry in parse_config()["ai"]["models"].items():
        provider = entry.get("provider")
        models[name] = ModelConfig(
            model=entry["model"].strip(),
            provider=providers[provider] if provider else None,
            reasoning_effort=_optional_string(entry, "reasoning_effort"),
        )
    return models


def _model_named(name: str) -> ModelConfig:
    """The `ai.models` entry `name`, or ModelConfig() for an empty name."""
    return ai_models()[name] if name else ModelConfig()


def code_review_model(role: str) -> ModelConfig:
    return _model_named(parse_config()["ai"]["code_review"][role])


def checkpatch_filter_model() -> ModelConfig:
    ai_filter = parse_config()["static_analysis"]["Checkpatch"]["ai_filter"]
    return _model_named(ai_filter["model"])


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
    elif path in MIN_VALUES and value < MIN_VALUES[path]:
        yield f"{name} must be at least {MIN_VALUES[path]}, not {value!r}"


def _string_errors(path: str, value: Any, required: bool = False) -> Iterator[str]:
    if value is not None and not isinstance(value, str):
        yield f"{path} must be a string, not {_type_name(value)}"
    elif required and not (value or "").strip():
        yield f"{path} is required"


def _name_errors(
    path: str, name: Any, section: str, names: Sequence[str]
) -> Iterator[str]:
    """An error if a non-empty string at `path` names no `section` entry."""
    if isinstance(name, str) and name and name not in names:
        yield f"{path} must name an {section} entry {list(names)}, not {name!r}"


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


def _provider_errors(path: str, entry: Any) -> Iterator[str]:
    yield from _entry_errors(path, entry, ProviderConfig._fields)
    if isinstance(entry, dict):
        yield from _string_errors(f"{path}.url", entry.get("url"), required=True)
        yield from _string_errors(f"{path}.api_key", entry.get("api_key"))
        headers = entry.get("extra_headers")
        if headers is not None:
            yield from _headers_errors(f"{path}.extra_headers", headers)


def _model_errors(path: str, entry: Any, providers: Sequence[str]) -> Iterator[str]:
    yield from _entry_errors(path, entry, ModelConfig._fields)
    if isinstance(entry, dict):
        provider = entry.get("provider")
        effort = entry.get("reasoning_effort")
        yield from _string_errors(f"{path}.model", entry.get("model"), required=True)
        yield from _string_errors(f"{path}.provider", provider)
        yield from _name_errors(f"{path}.provider", provider, "ai.providers", providers)
        yield from _string_errors(f"{path}.reasoning_effort", effort)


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

    providers = _dict_at(config, "ai", "providers")
    for name, entry in providers.items():
        yield from _provider_errors(f"ai.providers.{name}", entry)

    models = _dict_at(config, "ai", "models")
    for name, entry in models.items():
        yield from _model_errors(f"ai.models.{name}", entry, list(providers))

    for path in MODEL_OPTIONS:
        name = _dict_at(config, *path[:-1]).get(path[-1])
        yield from _name_errors(".".join(path), name, "ai.models", list(models))

    for address, entry in _dict_at(config, "mail", "deprecated_lists").items():
        yield from _deprecated_list_errors(f"mail.deprecated_lists.{address}", entry)


def validate_config() -> None:
    """Raise ValueError listing every invalid option, one per line."""
    errors = list(_config_errors(parse_config()))
    if errors:
        raise ValueError("\n".join(errors))


def _read_user_config_for_edit() -> MutableMapping[str, Any]:
    if not USER_CONFIG_PATH.exists():
        return {}

    with open(USER_CONFIG_PATH, "r", encoding="utf-8") as file:
        user_options = yaml.safe_load(file)

    if user_options is None:
        return {}
    if not isinstance(user_options, MutableMapping):
        raise ValueError(f"Config must be a dictionary, got {type(user_options)}")
    return user_options


def _write_user_config(user_options: MutableMapping[str, Any]) -> None:
    """Atomically write user overrides."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(dir=CONFIG_DIR, suffix=".yaml")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            yaml.safe_dump(user_options, file, sort_keys=False)
        os.replace(temp_path, USER_CONFIG_PATH)
    finally:
        Path(temp_path).unlink(missing_ok=True)


def update_user_config(key_path: Sequence[str], value: Any) -> None:
    """
    Sets a single (possibly nested) key in user_config.yaml to ``value``, leaving every
    other key untouched. ``key_path`` is walked/created one level at a time, e.g.
    ``("mail", "imap", "ssl")``.
    """
    user_options = _read_user_config_for_edit()

    node = user_options
    for key in key_path[:-1]:
        child = node.get(key)
        if not isinstance(child, MutableMapping):
            child = {}
            node[key] = child
        node = child
    node[key_path[-1]] = value

    _write_user_config(user_options)


def _delete_at_path(tree: MutableMapping[str, Any], key_path: Sequence[str]) -> None:
    if not key_path:
        tree.clear()
        return
    node = tree
    for key in key_path[:-1]:
        child = node.get(key)
        if not isinstance(child, MutableMapping):
            return
        node = child
    node.pop(key_path[-1], None)


def reset_user_config(key_path: Sequence[str]) -> None:
    """
    Removes any override at ``key_path`` from user_config.yaml, so ``parse_config()``
    falls back to the shipped default there. An empty ``key_path`` wipes the whole
    file. A no-op if the user config file doesn't exist yet.
    """
    if not USER_CONFIG_PATH.exists():
        return

    user_options = _read_user_config_for_edit()
    _delete_at_path(user_options, key_path)
    _write_user_config(user_options)
