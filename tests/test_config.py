# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause

"""Validation of the merged configuration."""

import pytest
import yaml

from patchwise.utils import config

# Stand-in shipped defaults, so that these tests don't change with the real ones.
DEFAULTS = {
    "flag": False,
    "count": 1,
    "name": "",
    "names": [],
    "block": {"flag": False},
    "table": {},
}


@pytest.fixture
def user_config(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    monkeypatch.setattr(config, "USER_CONFIG_PATH", path)
    return path


@pytest.fixture
def defaults(tmp_path, monkeypatch):
    path = tmp_path / "defaults.yaml"
    path.write_text(yaml.safe_dump(DEFAULTS))
    monkeypatch.setattr(config, "DEFAULT_CONFIG_PATH", path)


def write(path, options):
    path.write_text(yaml.safe_dump(options))


def invalid_options():
    """The options validate_config() reports, from the start of each error."""
    try:
        config.validate_config()
    except ValueError as e:
        return [error.split()[0] for error in str(e).splitlines()]
    return []


def nested(path, value):
    for key in reversed(path):
        value = {key: value}
    return value


def test_shipped_defaults_are_valid(user_config):
    assert invalid_options() == []


@pytest.mark.parametrize(
    "contents",
    [
        None,
        "",
        "block: {}\n",
        "block: null\n",
        "block:\n  flag: null\n",
        yaml.safe_dump(DEFAULTS),
    ],
    ids=["missing", "empty", "empty-block", "null-block", "null-option", "copy"],
)
def test_overrides_that_change_nothing_keep_the_default_config(
    defaults, user_config, contents
):
    if contents is not None:
        user_config.write_text(contents)
    assert config.is_default_config()


def test_a_changed_option_is_not_the_default_config(defaults, user_config):
    write(user_config, {"flag": True})
    assert not config.is_default_config()


def test_options_with_the_type_of_their_default_are_valid(defaults, user_config):
    write(
        user_config,
        {
            "flag": True,
            "count": 2,
            "name": "x",
            "names": ["a"],
            "block": {"flag": True},
            "table": {"key": "value"},
        },
    )
    assert invalid_options() == []


def test_every_option_without_the_type_of_its_default_is_reported(
    defaults, user_config
):
    write(
        user_config,
        {
            "flag": 1,  # Not a boolean, though Python treats 1 as True.
            "count": True,
            "name": 1,
            "names": [1],
            "block": {"flag": "no"},
            "table": [],
        },
    )
    assert sorted(invalid_options()) == [
        "block.flag",
        "count",
        "flag",
        "name",
        "names",
        "table",
    ]


def test_an_option_must_be_one_of_its_choices(defaults, user_config, monkeypatch):
    monkeypatch.setitem(config.CHOICES, ("name",), ("a", "b"))
    write(user_config, {"name": "c"})
    assert invalid_options() == ["name"]
    write(user_config, {"name": "b"})
    assert invalid_options() == []


def test_an_option_must_meet_its_minimum(defaults, user_config, monkeypatch):
    monkeypatch.setitem(config.MIN_VALUES, ("count",), 0)
    write(user_config, {"count": -1})
    assert invalid_options() == ["count"]
    write(user_config, {"count": 0})
    assert invalid_options() == []


@pytest.mark.parametrize("option", config.MODEL_OPTIONS, ids=".".join)
def test_a_model_option_must_name_an_ai_models_entry(user_config, option):
    models = {"ai": {"models": {"m": {"model": "a/b"}}}}
    write(user_config, config._merge_overrides(models, nested(option, "missing")))
    assert invalid_options() == [".".join(option)]
    write(user_config, config._merge_overrides(models, nested(option, "m")))
    assert invalid_options() == []


def test_a_models_provider_must_name_an_ai_providers_entry(user_config):
    model = {"model": "a/b", "provider": "p"}
    write(user_config, {"ai": {"models": {"m": model}}})
    assert invalid_options() == ["ai.models.m.provider"]
    write(
        user_config, {"ai": {"models": {"m": model}, "providers": {"p": {"url": "u"}}}}
    )
    assert invalid_options() == []
