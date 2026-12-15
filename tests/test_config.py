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


def test_shipped_defaults_are_valid(user_config):
    assert invalid_options() == []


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
