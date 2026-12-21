# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause

import io
from types import SimpleNamespace
from unittest.mock import patch

import blessed
import pytest
from blessed.keyboard import Keystroke

from patchwise.utils import config, config_tui


@pytest.fixture(autouse=True)
def _isolated_user_config(monkeypatch, tmp_path):
    """Redirect the user config to a temp dir so no test can touch the real one."""
    config_dir = tmp_path / "config"
    monkeypatch.setattr(config, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(
        config, "USER_CONFIG_PATH", config_dir / "patchwise_config.yaml"
    )


def _term(force_styling: bool = False) -> "blessed.Terminal":
    return blessed.Terminal(stream=io.StringIO(), force_styling=force_styling)


def test_bool_leaf_tagged_default_and_toggle_persists():
    node = {"ssl": True}
    defaults_root = {"mail": {"imap": {"ssl": True}}}
    key_path = ("mail", "imap", "ssl")

    item = config_tui._build_leaf_item(node, "ssl", key_path, defaults_root)

    assert "(default)" in item.text
    assert "ssl = True" in item.text

    with patch.object(config_tui, "update_user_config") as mock_update:
        item.action()

    assert node["ssl"] is False
    mock_update.assert_called_once_with(key_path, False)
    assert "(user)" in item.text


def test_long_string_leaf_label_is_truncated():
    long_message = "PatchWise uses LiteLLM " * 20
    node = {"message": long_message}
    defaults_root = {"api_key_disclaimer": {"message": long_message}}
    key_path = ("api_key_disclaimer", "message")

    item = config_tui._build_leaf_item(node, "message", key_path, defaults_root)

    text = item.text
    assert len(text) <= config_tui.FALLBACK_LABEL_WIDTH
    assert text.endswith("…")
    # The untruncated value is still what gets edited/persisted.
    assert node["message"] == long_message


def test_str_leaf_tagged_user_when_overridden():
    node = {"server": "custom.example.com"}
    defaults_root = {"mail": {"imap": {"server": "imap.example.com"}}}
    key_path = ("mail", "imap", "server")

    item = config_tui._build_leaf_item(node, "server", key_path, defaults_root)

    text = item.text
    assert "(user)" in text
    assert "custom.example.com" in text


def test_sensitive_values_are_masked_in_leaf_and_map_labels():
    api_key = "provider-secret-value"
    node = {
        "providers": {"example": {"url": "https://example.com", "api_key": api_key}}
    }
    key_path = ("ai", "providers")
    defaults_root = {"ai": {"providers": {}}}

    submenu = config_tui.Menu("providers")
    config_tui._populate_map_submenu(
        submenu, node, "providers", key_path, defaults_root, {}
    )

    assert api_key not in submenu.items[0].text
    provider_menu = submenu.items[0].submenu
    assert provider_menu is not None
    api_key_item = next(
        item for item in provider_menu.items if item.key_path[-1] == "api_key"
    )
    assert api_key not in api_key_item.text
    assert "***" in api_key_item.text


@pytest.mark.parametrize(
    ("section", "field"), [("ai", "api_key"), ("mail", "password")]
)
def test_sensitive_scalar_label_and_edit_prompt_are_masked(section, field):
    secret = "stored-secret-value"
    node = {field: secret}
    key_path = (section, field)
    defaults_root = {section: {field: ""}}
    item = config_tui._build_leaf_item(node, field, key_path, defaults_root)

    assert secret not in item.text
    assert "***" in item.text

    with (
        patch.object(config_tui, "_prompt_text", return_value="new-secret") as prompt,
        patch.object(config_tui, "update_user_config"),
    ):
        config_tui._edit_scalar(node, field, key_path)

    prompt.assert_called_once_with(f"Edit {field}:", "", secret=True)


def test_provider_api_key_edit_does_not_prefill_secret():
    node = {"api_key": "provider-secret-value"}
    key_path = ("ai", "providers", "example", "api_key")

    with (
        patch.object(config_tui, "_prompt_text", return_value="new-secret") as prompt,
        patch.object(config_tui, "update_user_config"),
    ):
        config_tui._edit_scalar(node, "api_key", key_path)

    prompt.assert_called_once_with("Edit api_key:", "", secret=True)


def test_scalar_edit_preserves_leading_and_trailing_spaces():
    node = {"password": "old"}
    key_path = ("mail", "password")

    with (
        patch.object(config_tui, "_prompt_text", return_value="  new secret  "),
        patch.object(config_tui, "update_user_config") as mock_update,
    ):
        config_tui._edit_scalar(node, "password", key_path)

    assert node["password"] == "  new secret  "
    mock_update.assert_called_once_with(key_path, "  new secret  ")


def test_disclaimer_message_is_editable_but_options_are_hidden():
    tree = {
        "api_key_disclaimer": {
            "message": "confirmation text",
            "options": ["Yes", "No"],
            "no_reprompt": False,
        }
    }

    menu = config_tui._build_menu(tree, tree, (), "root", {})
    disclaimer_menu = menu.items[0].submenu

    assert disclaimer_menu is not None
    assert [item.text for item in disclaimer_menu.items] == [
        "message = confirmation text  (default)",
        "no_reprompt = False  (default)",
        "Restore Defaults",
    ]


def test_scalar_edit_persists_new_string_value():
    node = {"server": "imap.example.com"}
    key_path = ("mail", "imap", "server")

    with (
        patch.object(config_tui, "_prompt_text", return_value="new.example.com"),
        patch.object(config_tui, "update_user_config") as mock_update,
    ):
        config_tui._edit_scalar(node, "server", key_path)

    assert node["server"] == "new.example.com"
    mock_update.assert_called_once_with(key_path, "new.example.com")


def test_scalar_edit_casts_back_to_int():
    node = {"port": 993}
    key_path = ("mail", "imap", "port")

    with (
        patch.object(config_tui, "_prompt_text", return_value="995"),
        patch.object(config_tui, "update_user_config") as mock_update,
    ):
        config_tui._edit_scalar(node, "port", key_path)

    assert node["port"] == 995
    mock_update.assert_called_once_with(key_path, 995)


def test_validate_scalar_rejects_value_below_minimum(monkeypatch):
    monkeypatch.setitem(config.MIN_VALUES, ("ai", "count"), 0)
    value, error = config_tui._validate_scalar(("ai", "count"), 5, "-1")
    assert value is None
    assert "at least 0" in (error or "")
    assert config_tui._validate_scalar(("ai", "count"), 5, "0") == (0, None)


def test_empty_extra_headers_can_be_added_and_are_masked():
    node = {"extra_headers": {}}
    key_path = ("ai", "extra_headers")
    defaults_root = {"ai": {"extra_headers": {}}}
    item = config_tui._build_string_map_item(
        node, "extra_headers", key_path, defaults_root, {}
    )
    submenu = item.submenu
    assert submenu is not None

    with (
        patch.object(
            config_tui, "_prompt_text", side_effect=["Authorization", "secret"]
        ) as prompt,
        patch.object(config_tui, "update_user_config") as mock_update,
    ):
        submenu.items[-2].action()

    assert node["extra_headers"] == {"Authorization": "secret"}
    mock_update.assert_called_once_with(
        ("ai", "extra_headers", "Authorization"), "secret"
    )
    prompt.assert_any_call("Value for Authorization:", "", secret=True)
    assert "secret" not in submenu.items[0].text
    assert "***" in submenu.items[0].text

    header_menu = submenu.items[0].submenu
    assert header_menu is not None
    delete_item = header_menu.items[-1]
    with (
        patch.object(config_tui, "_prompt_text", return_value="delete"),
        patch.object(config_tui, "reset_user_config") as mock_reset,
    ):
        assert delete_item.action() is True

    mock_reset.assert_called_once_with(("ai", "extra_headers", "Authorization"))
    assert node["extra_headers"] == {}


@pytest.mark.parametrize("map_kind", ["structured", "string"])
def test_map_add_reprompts_when_key_already_exists(map_kind):
    if map_kind == "structured":
        key = "deprecated_lists"
        key_path = ("mail", key)
        old_entry = {"replacement": "new-list", "message": "Use the new list."}
        node = {key: {"old-list": old_entry.copy()}}
        submenu = config_tui.Menu(key)
        config_tui._populate_map_submenu(
            submenu, node, key, key_path, {"mail": {key: {}}}, {}
        )
        add_action = submenu.items[-2].action
        prompts = [
            "old-list",
            "new-list",
            "replacement-list",
            "Use the replacement list.",
        ]
        new_entry = {
            "replacement": "replacement-list",
            "message": "Use the replacement list.",
        }
        expected_path = key_path + ("new-list",)
    else:
        key = "extra_headers"
        key_path = ("ai", key)
        node = {key: {"Authorization": "old-secret"}}
        item = config_tui._build_string_map_item(
            node, key, key_path, {"ai": {key: {}}}, {}
        )
        submenu = item.submenu
        assert submenu is not None
        add_action = submenu.items[-2].action
        prompts = ["Authorization", "X-New", "new-secret"]
        new_entry = "new-secret"
        expected_path = key_path + ("X-New",)

    with (
        patch.object(config_tui, "_prompt_text", side_effect=prompts) as prompt,
        patch.object(config_tui, "update_user_config") as mock_update,
    ):
        add_action()

    duplicate_prompt = (
        "'old-list' already exists. Choose a different key for deprecated_lists:"
        if map_kind == "structured"
        else "'Authorization' already exists. Choose a different key for extra_headers:"
    )
    assert prompt.call_args_list[1].args[0] == duplicate_prompt
    assert node[key]["old-list" if map_kind == "structured" else "Authorization"] == (
        old_entry if map_kind == "structured" else "old-secret"
    )
    assert node[key]["new-list" if map_kind == "structured" else "X-New"] == new_entry
    mock_update.assert_called_once_with(expected_path, new_entry)


def test_sparse_provider_and_model_entries_expose_optional_fields():
    defaults_root = {"ai": {"providers": {}, "models": {}}}
    providers_node = {"providers": {"custom": {"url": "https://example.com"}}}
    providers_menu = config_tui.Menu("providers")
    config_tui._populate_map_submenu(
        providers_menu,
        providers_node,
        "providers",
        ("ai", "providers"),
        defaults_root,
        {},
    )
    provider_entry_menu = providers_menu.items[0].submenu
    assert provider_entry_menu is not None
    provider_fields = {item.key_path: item for item in provider_entry_menu.items}
    assert ("ai", "providers", "custom", "api_key") in provider_fields
    headers_item = provider_fields[("ai", "providers", "custom", "extra_headers")]
    assert headers_item.submenu is not None
    assert [item.text for item in headers_item.submenu.items] == [
        "Add new item...",
        "Restore Defaults",
    ]

    models_node = {"models": {"sparse": {"model": "vendor/model"}}}
    models_menu = config_tui.Menu("models")
    config_tui._populate_map_submenu(
        models_menu,
        models_node,
        "models",
        ("ai", "models"),
        defaults_root,
        {},
    )
    model_entry_menu = models_menu.items[0].submenu
    assert model_entry_menu is not None
    model_paths = {item.key_path for item in model_entry_menu.items}
    assert ("ai", "models", "sparse", "provider") in model_paths
    assert ("ai", "models", "sparse", "reasoning_effort") in model_paths


def test_provider_add_creates_an_editable_extra_headers_map():
    node = {"providers": {}}
    key_path = ("ai", "providers")
    defaults_root = {"ai": {"providers": {}}}
    submenu = config_tui.Menu("providers")
    config_tui._populate_map_submenu(
        submenu, node, "providers", key_path, defaults_root, {}
    )

    with (
        patch.object(
            config_tui,
            "_prompt_text",
            side_effect=["custom", "https://example.com", "provider-secret"],
        ),
        patch.object(config_tui, "update_user_config") as mock_update,
    ):
        submenu.items[-2].action()

    provider = node["providers"]["custom"]
    assert provider == {
        "extra_headers": {},
        "url": "https://example.com",
        "api_key": "provider-secret",
    }
    mock_update.assert_called_once_with(key_path + ("custom",), provider)
    provider_menu = submenu.items[0].submenu
    assert provider_menu is not None
    headers_item = next(
        item
        for item in provider_menu.items
        if item.key_path == ("ai", "providers", "custom", "extra_headers")
    )
    assert headers_item.submenu is not None
    assert [item.text for item in headers_item.submenu.items] == [
        "Add new item...",
        "Restore Defaults",
    ]


def test_map_entry_can_be_deleted_without_resetting_the_map():
    node = {"models": {"opus": {"model": "model-name"}}}
    key_path = ("ai", "models")
    defaults_root = {"ai": {"models": {}}}
    submenu = config_tui.Menu("models")
    config_tui._populate_map_submenu(
        submenu, node, "models", key_path, defaults_root, {}
    )
    entry_menu = submenu.items[0].submenu
    assert entry_menu is not None
    delete_item = next(
        item for item in entry_menu.items if item.text == "Delete this entry..."
    )

    with (
        patch.object(config_tui, "_prompt_text", return_value="delete"),
        patch.object(config_tui, "reset_user_config") as mock_reset,
    ):
        assert delete_item.action() is True

    mock_reset.assert_called_once_with(("ai", "models", "opus"))
    assert node["models"] == {}
    assert [item.text for item in submenu.items] == [
        "Add new item...",
        "Restore Defaults",
    ]


def test_scalar_edit_cancelled_leaves_value_untouched():
    node = {"server": "imap.example.com"}
    key_path = ("mail", "imap", "server")

    with (
        patch.object(config_tui, "_prompt_text", return_value=None),
        patch.object(config_tui, "update_user_config") as mock_update,
    ):
        config_tui._edit_scalar(node, "server", key_path)

    assert node["server"] == "imap.example.com"
    mock_update.assert_not_called()


def test_list_leaf_delete_item_persists_shortened_list():
    node = {"blocklist": ["a", "b", "c"]}
    key_path = ("indexing", "blocklist")
    defaults_root = {"indexing": {"blocklist": ["a", "b", "c"]}}

    submenu = config_tui.Menu("blocklist")
    config_tui._populate_list_submenu(
        submenu, node, "blocklist", key_path, defaults_root
    )

    # Items: [0] a, [1] b, [2] c, Add new item..., Restore Defaults
    assert len(submenu.items) == 5

    with (
        patch.object(config_tui, "update_user_config") as mock_update,
        patch.object(config_tui, "_prompt_text", return_value="delete"),
    ):
        submenu.items[1].action()  # delete "b"

    assert node["blocklist"] == ["a", "c"]
    mock_update.assert_called_once_with(key_path, ["a", "c"])
    assert (
        len(submenu.items) == 4
    )  # re-populated: a, c, Add new item..., Restore Defaults


def test_list_leaf_delete_cancelled_keeps_item():
    node = {"blocklist": ["keep-me"]}
    submenu = config_tui.Menu("blocklist")
    config_tui._populate_list_submenu(
        submenu,
        node,
        "blocklist",
        ("indexing", "blocklist"),
        {},
    )

    with (
        patch.object(config_tui, "_prompt_text", return_value="no"),
        patch.object(config_tui, "update_user_config") as mock_update,
    ):
        submenu.items[0].action()

    assert node["blocklist"] == ["keep-me"]
    mock_update.assert_not_called()


def test_list_leaf_add_item_persists_appended_list():
    node = {"blocklist": ["a"]}
    key_path = ("indexing", "blocklist")
    defaults_root = {"indexing": {"blocklist": ["a"]}}

    submenu = config_tui.Menu("blocklist")
    config_tui._populate_list_submenu(
        submenu, node, "blocklist", key_path, defaults_root
    )

    add_item = submenu.items[-2]
    assert "Add new item" in add_item.text

    with (
        patch.object(config_tui, "_prompt_text", return_value="new-item"),
        patch.object(config_tui, "update_user_config") as mock_update,
    ):
        add_item.action()

    assert node["blocklist"] == ["a", "new-item"]
    mock_update.assert_called_once_with(key_path, ["a", "new-item"])


def test_build_menu_creates_submenu_for_nested_dict():
    tree = {"mail": {"imap": {"ssl": True}}}
    menu = config_tui._build_menu(tree, tree, (), "root", {})

    assert len(menu.items) == 2  # mail section + Restore Defaults
    mail_item = menu.items[0]
    assert mail_item.submenu is not None
    assert mail_item.submenu.title == "mail"


def test_build_menu_exposes_config_sections_alongside_log_level():
    tree = {"log_level": "INFO", "ai": {}, "mail": {}, "static_analysis": {}}

    menu = config_tui._build_menu(tree, tree, (), "root", {})

    assert [item.text for item in menu.items] == [
        "log_level = INFO  (default)",
        "ai",
        "mail",
        "static_analysis",
        "Restore Defaults",
    ]


def test_build_menu_creates_list_item_for_list_value():
    tree = {"indexing": {"blocklist": ["a", "b"]}}
    menu = config_tui._build_menu(tree, tree, (), "root", {})

    blocklist_menu = menu.items[0].submenu
    list_item = blocklist_menu.items[0]
    assert list_item.submenu is not None


def test_build_menu_wires_key_path_and_description_into_leaf():
    tree = {"mail": {"imap": {"ssl": True}}}
    descriptions = {("mail", "imap", "ssl"): "Whether to connect over SSL."}
    menu = config_tui._build_menu(tree, tree, (), "root", descriptions)

    ssl_item = menu.items[0].submenu.items[0].submenu.items[0]
    assert ssl_item.key_path == ("mail", "imap", "ssl")


def test_parse_descriptions_collects_comment_above_key(tmp_path):
    yaml_path = tmp_path / "config.yaml"
    yaml_path.write_text(
        "top:\n"
        "    # First line.\n"
        "    # Second line.\n"
        "    nested: 1\n"
        "    no_comment: 2\n"
    )

    descriptions = config_tui._parse_descriptions(yaml_path)

    assert descriptions[("top", "nested")] == "First line.\nSecond line."
    assert ("top", "no_comment") not in descriptions


def test_parse_descriptions_skips_commented_yaml_keys(tmp_path):
    yaml_path = tmp_path / "config.yaml"
    yaml_path.write_text(
        "indexing:\n"
        "    cache:\n"
        "        # schema_version: optional override\n"
        "    # Patterns excluded from indexing.\n"
        "    blocklist:\n"
        "        - '**/out/'\n"
    )

    descriptions = config_tui._parse_descriptions(yaml_path)

    assert descriptions[("indexing", "blocklist")] == "Patterns excluded from indexing."
    assert "schema_version" not in descriptions[("indexing", "blocklist")]


def test_render_frame_shows_current_item_description():
    descriptions = {("k",): "Some helpful explanation."}
    menu = config_tui.Menu("title", "subtitle", descriptions)
    menu.items.append(config_tui.Item("k", action=lambda: None, key_path=("k",)))
    menu.current_option = 0

    frame = config_tui._render_frame(_term(), menu)

    assert "Some helpful explanation." in frame


def test_render_frame_clears_screen_before_content():
    """Every frame is a full, stateless redraw (home+clear, then content) — there
    is no persistent pad/state a mutation could leave stale content in, unlike the
    old cursesmenu-based draw() which had to erase its pad explicitly to avoid
    leftover characters from a previous, longer draw."""
    menu = config_tui.Menu("title", "subtitle", {})

    frame = config_tui._render_frame(_term(force_styling=True), menu)

    term = _term(force_styling=True)
    assert frame.startswith(term.home + term.clear)


def test_list_submenu_add_then_delete_rebuilds_items_correctly():
    node = {"options": ["Yes", "No", "Maybe"]}
    key_path = ("x", "options")
    defaults_root = {"x": {"options": ["Yes", "No", "Maybe"]}}

    submenu = config_tui.Menu("options", "sub", {})
    config_tui._populate_list_submenu(submenu, node, "options", key_path, defaults_root)
    submenu.current_option = len(submenu.items) - 2  # "Add new item..."

    with patch.object(config_tui, "_prompt_text", return_value="testitem"):
        submenu.items[-2].action()  # add

    assert [i.text for i in submenu.items] == [
        "[0] Yes  (press Enter to delete)",
        "[1] No  (press Enter to delete)",
        "[2] Maybe  (press Enter to delete)",
        "[3] testitem  (press Enter to delete)",
        "Add new item...",
        "Restore Defaults",
    ]

    with (
        patch.object(config_tui, "update_user_config"),
        patch.object(config_tui, "_prompt_text", return_value="delete"),
    ):
        for _ in range(4):
            submenu.items[0].action()  # delete down to empty list

    assert [i.text for i in submenu.items] == [
        "Add new item...",
        "Restore Defaults",
    ]


def test_list_item_label_tracks_terminal_width(monkeypatch):
    monkeypatch.setattr(config_tui, "_ACTIVE_TERM", SimpleNamespace(width=30))
    item = config_tui._list_item_label_fn(0, "long-value-" * 10)

    narrow_label = item()
    monkeypatch.setattr(config_tui, "_ACTIVE_TERM", SimpleNamespace(width=50))
    wide_label = item()

    assert len(narrow_label) <= 26
    assert len(wide_label) <= 46
    assert len(wide_label) > len(narrow_label)


def test_populate_map_submenu_lists_entries_and_add_control():
    node = {"models": {"opus": {"model": "anthropic/claude-opus-5-5", "provider": ""}}}
    key_path = ("ai", "models")
    defaults_root = {"ai": {"models": {}}}

    submenu = config_tui.Menu("models")
    config_tui._populate_map_submenu(
        submenu, node, "models", key_path, defaults_root, {}
    )

    assert submenu.items[0].text.startswith("opus = {")
    assert [i.text for i in submenu.items[1:]] == [
        "Add new item...",
        "Restore Defaults",
    ]


def test_map_add_item_persists_new_key_value():
    node = {"models": {}}
    key_path = ("ai", "models")
    defaults_root = {"ai": {"models": {}}}

    submenu = config_tui.Menu("models")
    config_tui._populate_map_submenu(
        submenu, node, "models", key_path, defaults_root, {}
    )
    add_item = submenu.items[-2]
    assert "Add new item" in add_item.text

    with (
        # A text field and a field that names an ai.providers entry.
        patch.dict(config_tui.MAP_ENTRY_FIELDS, {key_path: ("model", "provider")}),
        patch.dict(config_tui.MAP_ENTRY_DEFAULTS, {key_path: {}}),
        patch.object(
            config_tui, "_prompt_text", side_effect=["opus", "anthropic/claude-opus"]
        ),
        patch.object(config_tui, "_choose_name", return_value="anthropic") as choose,
        patch.object(config_tui, "update_user_config") as mock_update,
    ):
        add_item.action()

    choose.assert_called_once_with(("ai", "models", "opus", "provider"), "")
    entry = {"model": "anthropic/claude-opus", "provider": "anthropic"}
    assert node["models"] == {"opus": entry}
    mock_update.assert_called_once_with(("ai", "models", "opus"), entry)
    assert submenu.items[0].text.startswith("opus = ")
    assert [i.text for i in submenu.items[1:]] == [
        "Add new item...",
        "Restore Defaults",
    ]


def test_build_menu_builds_map_item_for_map_entry_path():
    tree = {
        "ai": {
            "models": {"opus": {"model": "anthropic/claude-opus-5-5", "provider": ""}}
        }
    }
    menu = config_tui._build_menu(tree, tree, (), "root", {})

    ai_menu = menu.items[0].submenu
    models_item = ai_menu.items[0]
    assert models_item.submenu is not None
    assert models_item.submenu.items[0].submenu is not None


def test_restore_defaults_confirmed_resets_list_and_persists():
    node = {"blocklist": ["a", "user-added"]}
    key_path = ("indexing", "blocklist")
    defaults_root = {"indexing": {"blocklist": ["a"]}}

    submenu = config_tui.Menu("blocklist")
    config_tui._populate_list_submenu(
        submenu, node, "blocklist", key_path, defaults_root
    )
    restore_item = submenu.items[-1]
    assert restore_item.text == "Restore Defaults"

    with (
        patch.object(config_tui, "_prompt_text", return_value="yes"),
        patch.object(config_tui, "reset_user_config") as mock_reset,
    ):
        restore_item.action()

    mock_reset.assert_called_once_with(key_path)
    assert node["blocklist"] == ["a"]
    assert [i.text for i in submenu.items] == [
        "[0] a  (press Enter to delete)",
        "Add new item...",
        "Restore Defaults",
    ]


def test_restore_defaults_not_confirmed_leaves_list_untouched():
    node = {"blocklist": ["a", "user-added"]}
    key_path = ("indexing", "blocklist")
    defaults_root = {"indexing": {"blocklist": ["a"]}}

    submenu = config_tui.Menu("blocklist")
    config_tui._populate_list_submenu(
        submenu, node, "blocklist", key_path, defaults_root
    )
    restore_item = submenu.items[-1]

    with (
        patch.object(config_tui, "_prompt_text", return_value="no"),
        patch.object(config_tui, "reset_user_config") as mock_reset,
    ):
        restore_item.action()

    mock_reset.assert_not_called()
    assert node["blocklist"] == ["a", "user-added"]


def test_restore_defaults_on_map_resets_entries_and_persists():
    node = {"models": {"opus": {"model": "anthropic/claude-opus-5-5", "provider": ""}}}
    key_path = ("ai", "models")
    defaults_root = {"ai": {"models": {}}}

    submenu = config_tui.Menu("models")
    config_tui._populate_map_submenu(
        submenu, node, "models", key_path, defaults_root, {}
    )
    restore_item = submenu.items[-1]

    with (
        patch.object(config_tui, "_prompt_text", return_value="yes"),
        patch.object(config_tui, "reset_user_config") as mock_reset,
    ):
        restore_item.action()

    mock_reset.assert_called_once_with(key_path)
    assert node["models"] == {}
    assert [i.text for i in submenu.items] == ["Add new item...", "Restore Defaults"]


def test_restore_defaults_on_section_rebuilds_nested_items():
    tree = {"mail": {"imap": {"ssl": False, "server": "custom.example.com"}}}
    defaults_root = {"mail": {"imap": {"ssl": True, "server": "imap.example.com"}}}
    menu = config_tui._build_menu(tree, defaults_root, (), "root", {})
    mail_menu = menu.items[0].submenu
    imap_menu = mail_menu.items[0].submenu
    restore_item = imap_menu.items[-1]
    assert restore_item.text == "Restore Defaults"

    with (
        patch.object(config_tui, "_prompt_text", return_value="yes"),
        patch.object(config_tui, "reset_user_config") as mock_reset,
    ):
        restore_item.action()

    mock_reset.assert_called_once_with(("mail", "imap"))
    assert tree["mail"]["imap"] == {"ssl": True, "server": "imap.example.com"}
    labels = [i.text for i in imap_menu.items]
    assert "ssl = True  (default)" in labels
    assert "server = imap.example.com  (default)" in labels


def test_restore_defaults_on_root_wipes_whole_config():
    tree = {"log_level": "DEBUG", "mail": {"imap": {"ssl": False}}}
    defaults_root = {"log_level": "INFO", "mail": {"imap": {"ssl": True}}}
    menu = config_tui._build_menu(tree, defaults_root, (), "root", {})
    restore_item = menu.items[-1]

    with (
        patch.object(config_tui, "_prompt_text", return_value="yes"),
        patch.object(config_tui, "reset_user_config") as mock_reset,
    ):
        restore_item.action()

    mock_reset.assert_called_once_with(())
    assert tree == {"log_level": "INFO", "mail": {"imap": {"ssl": True}}}


def test_restore_action_does_not_alias_defaults_root():
    """A restore must deep-copy the default subtree — aliasing defaults_root's own
    nested dict/list would let a later edit on the restored node mutate
    defaults_root itself, corrupting unrelated (default) tags elsewhere."""
    tree = {"indexing": {"blocklist": ["a", "extra"]}}
    defaults_root = {"indexing": {"blocklist": ["a"]}}
    menu = config_tui._build_menu(tree, defaults_root, (), "root", {})
    blocklist_menu = menu.items[0].submenu.items[0].submenu
    restore_item = blocklist_menu.items[-1]

    with (
        patch.object(config_tui, "_prompt_text", return_value="yes"),
        patch.object(config_tui, "reset_user_config"),
    ):
        restore_item.action()

    tree["indexing"]["blocklist"].append("mutated-after-restore")

    assert defaults_root["indexing"]["blocklist"] == ["a"]


def test_run_menu_left_arrow_at_root_is_noop_not_quit():
    """Left/Escape at the root menu must not pop the last menu off the
    navigation stack — that would empty the stack and end the loop, silently
    exiting the whole editor instead of just staying on the home screen."""
    menu = config_tui.Menu("root")
    menu.items.append(config_tui.Item("leaf", action=lambda: None))
    term = _term()

    keys = iter(
        [
            Keystroke("left", code=term.KEY_LEFT, name="KEY_LEFT"),
            Keystroke("escape", code=term.KEY_ESCAPE, name="KEY_ESCAPE"),
            Keystroke("q"),
        ]
    )

    with patch.object(term, "inkey", side_effect=lambda timeout=None: next(keys)):
        config_tui._run_menu(term, menu)  # returns instead of hanging/erroring


def test_run_menu_left_arrow_backs_out_of_submenu_without_quitting():
    submenu = config_tui.Menu("child")
    submenu.items.append(config_tui.Item("leaf", action=lambda: None))
    root = config_tui.Menu("root")
    root.items.append(config_tui.Item("child", submenu=submenu))
    term = _term()

    keys = iter(
        [
            Keystroke("right", code=term.KEY_RIGHT, name="KEY_RIGHT"),
            Keystroke("left", code=term.KEY_LEFT, name="KEY_LEFT"),
            Keystroke("left", code=term.KEY_LEFT, name="KEY_LEFT"),
            Keystroke("q"),
        ]
    )

    with patch.object(term, "inkey", side_effect=lambda timeout=None: next(keys)):
        config_tui._run_menu(term, root)


def test_run_menu_redraws_after_input_but_not_while_idle():
    menu = config_tui.Menu("root")
    menu.items.extend([config_tui.Item("first"), config_tui.Item("second")])
    term = _term()
    keys = iter(
        [
            None,
            Keystroke("down", code=term.KEY_DOWN, name="KEY_DOWN"),
            Keystroke("q"),
        ]
    )

    with (
        patch.object(term, "inkey", side_effect=lambda timeout=None: next(keys)),
        patch.object(config_tui, "_draw") as draw,
    ):
        config_tui._run_menu(term, menu)

    assert menu.current_option == 1
    assert draw.call_count == 2


def test_prompt_choice_does_not_redraw_while_idle():
    term = _term()
    keys = iter(
        [
            None,
            Keystroke("down", code=term.KEY_DOWN, name="KEY_DOWN"),
            Keystroke("\r", code=term.KEY_ENTER, name="KEY_ENTER"),
        ]
    )

    with (
        patch.object(config_tui, "_ACTIVE_TERM", term),
        patch.object(term, "inkey", side_effect=lambda timeout=None: next(keys)),
        patch.object(config_tui, "_draw") as draw,
    ):
        choice = config_tui._prompt_choice(
            "Choose a model", [("one", "One"), ("two", "Two")], "one"
        )

    assert choice == "two"
    assert draw.call_count == 2


def test_prompt_text_masks_secret_input():
    term = _term()
    secret = " topsecret-value "
    keys = iter([Keystroke(char) for char in secret] + [Keystroke("\r")])
    with (
        patch.object(config_tui, "_ACTIVE_TERM", term),
        patch.object(term, "inkey", side_effect=lambda timeout=None: next(keys)),
    ):
        entered = config_tui._prompt_text("API key:", "", secret=True)

    assert entered == secret
    assert secret not in term.stream.getvalue()
    assert "*" * len(secret) in term.stream.getvalue()


def test_scalar_edit_reprompts_on_invalid_int_then_saves():
    node = {"port": 993}
    key_path = ("mail", "imap", "port")

    with (
        patch.object(
            config_tui, "_prompt_text", side_effect=["not-a-number", "995"]
        ) as mock_prompt,
        patch.object(config_tui, "update_user_config") as mock_update,
    ):
        config_tui._edit_scalar(node, "port", key_path)

    assert mock_prompt.call_count == 2
    assert "not a valid integer" in mock_prompt.call_args_list[1].args[0]
    assert node["port"] == 995
    mock_update.assert_called_once_with(key_path, 995)


def test_scalar_edit_invalid_then_cancel_leaves_value_untouched():
    node = {"port": 993}

    with (
        patch.object(config_tui, "_prompt_text", side_effect=["abc", None]),
        patch.object(config_tui, "update_user_config") as mock_update,
    ):
        config_tui._edit_scalar(node, "port", ("mail", "imap", "port"))

    assert node["port"] == 993
    mock_update.assert_not_called()


@pytest.mark.parametrize(
    ("key", "key_path", "current", "selected", "choices"),
    [
        (
            "log_level",
            ("log_level",),
            "INFO",
            "DEBUG",
            ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        ),
        (
            "output_format",
            ("ai", "output_format"),
            "inline",
            "gerrit",
            ["inline", "gerrit"],
        ),
        ("send_mode", ("mail", "send_mode"), 2, 0, [0, 1, 2]),
    ],
)
def test_scalar_edit_offers_configured_choices(
    key, key_path, current, selected, choices
):
    node = {key: current}

    with (
        patch.object(config_tui, "_prompt_choice", return_value=selected) as prompt,
        patch.object(config_tui, "_prompt_text") as text_prompt,
        patch.object(config_tui, "update_user_config") as mock_update,
    ):
        config_tui._edit_scalar(node, key, key_path)

    prompt.assert_called_once_with(
        f"Edit {key}:",
        [(value, str(value)) for value in choices],
        current,
        key_path=key_path,
        descriptions=None,
    )
    text_prompt.assert_not_called()
    assert node[key] == selected
    assert type(node[key]) is type(selected)
    mock_update.assert_called_once_with(key_path, selected)


def test_send_mode_choice_shows_description_and_saves_without_text_input():
    key_path = ("mail", "send_mode")
    description = "Choose how review replies are addressed."
    descriptions = {key_path: description}
    node = {"send_mode": 2}
    term = _term()
    keys = iter(
        [
            Keystroke("down", code=term.KEY_DOWN, name="KEY_DOWN"),
            Keystroke("\r", code=term.KEY_ENTER, name="KEY_ENTER"),
        ]
    )
    frames = []

    with (
        patch.object(config_tui, "_ACTIVE_TERM", term),
        patch.object(term, "inkey", side_effect=lambda timeout=None: next(keys)),
        patch.object(
            config_tui,
            "_draw",
            side_effect=lambda active_term, menu: frames.append(
                config_tui._render_frame(active_term, menu)
            ),
        ),
        patch.object(config_tui, "_prompt_text") as text_prompt,
        patch.object(config_tui, "update_user_config") as mock_update,
    ):
        config_tui._edit_scalar(node, "send_mode", key_path, descriptions)

    lines = frames[0].splitlines()
    assert lines.index(description) > lines.index("0")
    assert node["send_mode"] == 0
    mock_update.assert_called_once_with(key_path, 0)
    text_prompt.assert_not_called()


def test_scalar_edit_choice_cancel_leaves_value_untouched():
    node = {"log_level": "INFO"}

    with (
        patch.object(config_tui, "_prompt_choice", return_value=None),
        patch.object(config_tui, "update_user_config") as mock_update,
    ):
        config_tui._edit_scalar(node, "log_level", ("log_level",))

    assert node["log_level"] == "INFO"
    mock_update.assert_not_called()
