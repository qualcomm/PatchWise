# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause

import os
import stat

import pytest
import yaml

from patchwise.utils import config


def _patch_paths(monkeypatch, tmp_path):
    default_path = tmp_path / "default_config.yaml"
    default_path.write_text(
        yaml.dump(
            {
                "log_level": "INFO",
                "mail": {"imap": {"server": "imap.example.com", "ssl": True}},
            }
        )
    )
    config_dir = tmp_path / "config_dir"
    user_path = config_dir / "patchwise_config.yaml"

    monkeypatch.setattr(config, "DEFAULT_CONFIG_PATH", default_path)
    monkeypatch.setattr(config, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(config, "USER_CONFIG_PATH", user_path)
    return default_path, user_path


def test_update_user_config_creates_minimal_file_on_first_write(monkeypatch, tmp_path):
    default_path, user_path = _patch_paths(monkeypatch, tmp_path)

    assert not user_path.exists()

    config.update_user_config(("log_level",), "DEBUG")

    assert user_path.exists()
    written = yaml.safe_load(user_path.read_text())
    # Only the edited key is written, nothing else is seeded.
    assert written == {"log_level": "DEBUG"}


def test_update_user_config_creates_nested_keys(monkeypatch, tmp_path):
    default_path, user_path = _patch_paths(monkeypatch, tmp_path)

    config.update_user_config(("mail", "imap", "ssl"), False)

    written = yaml.safe_load(user_path.read_text())
    # Only the edited nested key is written
    assert written == {"mail": {"imap": {"ssl": False}}}
    # The full merged config includes the default for server
    merged = config.parse_config()
    assert merged["mail"]["imap"]["ssl"] is False
    assert merged["mail"]["imap"]["server"] == "imap.example.com"


def test_update_user_config_leaves_unrelated_keys_untouched(monkeypatch, tmp_path):
    default_path, user_path = _patch_paths(monkeypatch, tmp_path)

    config.update_user_config(("log_level",), "DEBUG")
    config.update_user_config(("mail", "imap", "server"), "custom.example.com")

    written = yaml.safe_load(user_path.read_text())
    # Only the edited keys are in the user file
    assert written["log_level"] == "DEBUG"
    assert written["mail"]["imap"]["server"] == "custom.example.com"
    assert "ssl" not in written.get("mail", {}).get("imap", {})
    # The full merged config includes the default for ssl
    merged = config.parse_config()
    assert merged["mail"]["imap"]["ssl"] is True


def test_update_user_config_does_not_modify_default_config(monkeypatch, tmp_path):
    default_path, user_path = _patch_paths(monkeypatch, tmp_path)
    original_default = default_path.read_text()

    config.update_user_config(("log_level",), "DEBUG")

    assert default_path.read_text() == original_default


def test_update_user_config_replaces_file_atomically(monkeypatch, tmp_path):
    _, user_path = _patch_paths(monkeypatch, tmp_path)
    user_path.parent.mkdir(parents=True)
    original = "# keep this file if saving fails\nmail:\n  password: secret\n"
    user_path.write_text(original)

    def fail_replace(source, destination):
        raise OSError("replace failed")

    monkeypatch.setattr(config.os, "replace", fail_replace)

    with pytest.raises(OSError, match="replace failed"):
        config.update_user_config(("log_level",), "DEBUG")

    assert user_path.read_text() == original
    assert list(user_path.parent.iterdir()) == [user_path]


def test_update_user_config_preserves_existing_key_order(monkeypatch, tmp_path):
    _, user_path = _patch_paths(monkeypatch, tmp_path)
    user_path.parent.mkdir(parents=True)
    user_path.write_text(
        "# user-maintained settings\nz_first: 1\na_second: 2 # keep this note\n"
    )

    config.update_user_config(("a_second",), 3)

    assert list(yaml.safe_load(user_path.read_text())) == ["z_first", "a_second"]


@pytest.mark.skipif(os.name != "posix", reason="POSIX file permissions")
def test_update_user_config_writes_private_file(monkeypatch, tmp_path):
    _, user_path = _patch_paths(monkeypatch, tmp_path)

    config.update_user_config(("mail", "password"), "secret")

    assert stat.S_IMODE(user_path.stat().st_mode) == 0o600


def test_parse_config_merges_user_overrides_over_defaults(monkeypatch, tmp_path):
    default_path, user_path = _patch_paths(monkeypatch, tmp_path)

    config.update_user_config(("mail", "imap", "ssl"), False)

    merged = config.parse_config()
    assert merged["mail"]["imap"]["ssl"] is False
    assert merged["mail"]["imap"]["server"] == "imap.example.com"
    assert merged["log_level"] == "INFO"


def test_reset_user_config_is_noop_when_file_missing(monkeypatch, tmp_path):
    default_path, user_path = _patch_paths(monkeypatch, tmp_path)
    assert not user_path.exists()

    config.reset_user_config(("log_level",))

    assert not user_path.exists()


def test_reset_user_config_removes_top_level_key(monkeypatch, tmp_path):
    default_path, user_path = _patch_paths(monkeypatch, tmp_path)
    config.update_user_config(("log_level",), "DEBUG")
    config.update_user_config(("mail", "imap", "ssl"), False)

    config.reset_user_config(("log_level",))

    written = yaml.safe_load(user_path.read_text())
    assert "log_level" not in written
    assert written["mail"]["imap"]["ssl"] is False
    merged = config.parse_config()
    assert merged["log_level"] == "INFO"


def test_reset_user_config_removes_nested_key_leaves_siblings(monkeypatch, tmp_path):
    default_path, user_path = _patch_paths(monkeypatch, tmp_path)
    config.update_user_config(("mail", "imap", "ssl"), False)
    config.update_user_config(("mail", "imap", "server"), "custom.example.com")

    config.reset_user_config(("mail", "imap", "ssl"))

    written = yaml.safe_load(user_path.read_text())
    assert "ssl" not in written["mail"]["imap"]
    assert written["mail"]["imap"]["server"] == "custom.example.com"
    merged = config.parse_config()
    assert merged["mail"]["imap"]["ssl"] is True


def test_reset_user_config_with_empty_path_wipes_whole_file(monkeypatch, tmp_path):
    default_path, user_path = _patch_paths(monkeypatch, tmp_path)
    config.update_user_config(("log_level",), "DEBUG")
    config.update_user_config(("mail", "imap", "ssl"), False)

    config.reset_user_config(())

    written = yaml.safe_load(user_path.read_text())
    assert written == {}
    merged = config.parse_config()
    assert merged["log_level"] == "INFO"
    assert merged["mail"]["imap"]["ssl"] is True
