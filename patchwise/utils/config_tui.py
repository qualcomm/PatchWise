# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause

"""Menuconfig-style editor for patchwise_config.yaml, built on ``blessed``.

``blessed`` re-measures the terminal (``term.height``/``term.width``) straight from
the tty rather than caching pad/window geometry, so redraws after input or a resize
use current dimensions. There is no persistent geometry that resize events can
desync (unlike a curses pad, whose cached row/column bookkeeping can go out of
bounds mid-resize and raise ``curses.error`` on an unguarded background thread).
This mirrors the terminal-control approach ``patchwise/ui/screen.py`` already uses
for the live review dashboard.

This module only translates the merged config dict into a tree of ``Menu``/``Item``
objects and persists edits immediately via
``patchwise.utils.config.update_user_config``.
"""

import copy
import re
import textwrap
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

import blessed

from patchwise.utils.config import (
    CHOICES,
    DEFAULT_CONFIG_PATH,
    MIN_VALUES,
    parse_config,
    read_from_config,
    reset_user_config,
    update_user_config,
)

KeyPath = Tuple[str, ...]

# Each map's "Add new item..." control prompts for a name and these fields.
MAP_ENTRY_FIELDS: Dict[KeyPath, Tuple[str, ...]] = {
    ("ai", "providers"): ("url", "api_key"),
    ("ai", "models"): ("model", "provider", "reasoning_effort"),
    ("mail", "deprecated_lists"): ("replacement", "message"),
}
# Optional fields shown in existing entries and used to seed new entries.
MAP_ENTRY_DEFAULTS: Dict[KeyPath, Dict[str, Any]] = {
    ("ai", "providers"): {"api_key": "", "extra_headers": {}},
    ("ai", "models"): {"provider": "", "reasoning_effort": ""},
    ("mail", "deprecated_lists"): {},
}
STRING_MAP_FIELDS: set[KeyPath] = {
    ("ai", "extra_headers"),
    ("ai", "providers", "*", "extra_headers"),
}

# String options that name an entry of another config dict, mapped to that dict
# and to what an empty value uses. Enter picks a name from a list rather than
# prompting for text. "*" matches any key.
NAME_CHOICES: Dict[KeyPath, Tuple[KeyPath, str]] = {
    ("ai", "code_review", "*"): (("ai", "models"), "ai.model"),
    ("ai", "models", "*", "provider"): (("ai", "providers"), "ai.provider"),
    ("static_analysis", "Checkpatch", "ai_filter", "model"): (
        ("ai", "models"),
        "ai.model",
    ),
}

HIDDEN_FIELDS: set[KeyPath] = {
    ("api_key_disclaimer", "options"),
}

# Credentials and custom header values are masked in labels and prompts.
SENSITIVE_FIELDS: set[KeyPath] = {
    ("mail", "password"),
    ("ai", "api_key"),
    ("ai", "extra_headers", "*"),
    ("ai", "providers", "*", "api_key"),
    ("ai", "providers", "*", "extra_headers", "*"),
}

# A label longer than the terminal width would wrap onto the next terminal row and
# shift every row drawn below it, since a frame is plain lines with no per-row
# clipping. LABEL_COLUMN mirrors the couple of columns of margin the description
# text below the item list is also given.
LABEL_COLUMN = 2
FALLBACK_LABEL_WIDTH = 76

# Rows reserved below the item list: one blank separator, then at least this
# many lines of the current item's description, or as many as the longest
# description in the menu needs, up to half the screen.
DESCRIPTION_LINES = 3

# Matches a "key:" or "key: value" line in default_config.yaml, capturing its
# indentation (to track nesting depth) and key name, so leading "# ..." comment
# blocks above it can be collected as that key's description.
_KEY_LINE_RE = re.compile(r"^( *)([A-Za-z0-9_.\-]+):(?:\s+(.*))?$")

# The Terminal currently driving the editor, if any. Used only to size labels to
# the live terminal width; falls back to FALLBACK_LABEL_WIDTH outside of a running
# editor (e.g. in tests, which build Item/Menu objects directly).
_ACTIVE_TERM: Optional["blessed.Terminal"] = None


def _parse_descriptions(yaml_path) -> Dict[KeyPath, str]:
    """Collect the "# ..." comment block directly above each key in a YAML file,
    keyed by that key's dotted path. Best-effort: a key with no comment above it
    simply has no entry. Skips commented-out YAML keys."""
    descriptions: Dict[KeyPath, str] = {}
    stack: List[Tuple[int, str]] = []
    pending: List[str] = []
    with open(yaml_path, "r") as f:
        for raw_line in f:
            line = raw_line.rstrip("\n")
            stripped = line.strip()
            if not stripped:
                pending = []
                continue
            if stripped.startswith("#"):
                # Keep the text's own indentation, e.g. of a YAML example.
                text = stripped[1:]
                # Skip commented-out YAML keys (e.g., "# schema_version: ...")
                if _KEY_LINE_RE.match(text.strip()):
                    pending = []
                    continue
                pending.append(text[1:] if text.startswith(" ") else text)
                continue
            match = _KEY_LINE_RE.match(line)
            if match is None or stripped.startswith("-"):
                pending = []
                continue
            indent = len(match.group(1))
            key = match.group(2)
            while stack and stack[-1][0] >= indent:
                stack.pop()
            key_path = tuple(k for _, k in stack) + (key,)
            stack.append((indent, key))
            if pending:
                descriptions[key_path] = "\n".join(pending)
            pending = []
    return descriptions


class Item:
    """One selectable row in a Menu.

    ``label_fn`` may be a plain string or a zero-arg callable recomputed on every
    render (so a leaf's "(user)"/"(default)" tag stays live after an edit).
    Exactly one of ``submenu``/``action`` is normally set: Enter pushes ``submenu``
    if present, otherwise calls ``action``. An action may return True to close the
    current submenu after it succeeds.
    """

    def __init__(
        self,
        label_fn: Union[str, Callable[[], str]],
        action: Optional[Callable[[], Any]] = None,
        submenu: Optional["Menu"] = None,
        key_path: Optional[KeyPath] = None,
    ) -> None:
        self.label_fn = label_fn
        self.action = action
        self.submenu = submenu
        self.key_path = key_path

    @property
    def text(self) -> str:
        return self.label_fn() if callable(self.label_fn) else self.label_fn


class Menu:
    """A titled, scrollable list of Items."""

    def __init__(
        self,
        title: str,
        subtitle: str = "",
        descriptions: Optional[Dict[KeyPath, str]] = None,
    ) -> None:
        self.title = title
        self.subtitle = subtitle
        self.descriptions: Dict[KeyPath, str] = (
            descriptions if descriptions is not None else {}
        )
        self.items: List[Item] = []
        self.current_option = 0

    def clamp_selection(self) -> None:
        if not self.items:
            self.current_option = 0
        else:
            self.current_option = max(0, min(self.current_option, len(self.items) - 1))


def _matches_path(pattern: KeyPath, key_path: KeyPath) -> bool:
    return len(pattern) == len(key_path) and all(
        part == "*" or part == key for part, key in zip(pattern, key_path)
    )


def _is_sensitive_field(key_path: KeyPath) -> bool:
    return any(_matches_path(pattern, key_path) for pattern in SENSITIVE_FIELDS)


def _is_string_map(key_path: KeyPath) -> bool:
    return any(_matches_path(pattern, key_path) for pattern in STRING_MAP_FIELDS)


def _display_value(value: Any, key_path: KeyPath) -> str:
    if _is_sensitive_field(key_path):
        return "***" if value else "(empty)"
    if isinstance(value, list):
        return "[" + ", ".join(str(item) for item in value) + "]"
    if isinstance(value, dict):
        fields = ", ".join(
            f"{key}: {_display_value(item, key_path + (key,))}"
            for key, item in value.items()
        )
        return "{" + fields + "}"
    return str(value)


def _available_label_width() -> int:
    if _ACTIVE_TERM is None or not _ACTIVE_TERM.width:
        return FALLBACK_LABEL_WIDTH
    return max(_ACTIVE_TERM.width - LABEL_COLUMN - 2, 10)


def _truncate_label(label: str) -> str:
    width = _available_label_width()
    if len(label) <= width:
        return label
    return label[: max(width - 1, 1)] + "…"


def _get_at_path(tree: Dict[str, Any], key_path: KeyPath) -> Tuple[bool, Any]:
    node: Any = tree
    for key in key_path:
        if not isinstance(node, dict) or key not in node:
            return False, None
        node = node[key]
    return True, node


def _is_overridden(
    current_value: Any, key_path: KeyPath, defaults_root: Dict[str, Any]
) -> bool:
    found, default_value = _get_at_path(defaults_root, key_path)
    return (not found) or (current_value != default_value)


def _leaf_label(
    key: str, value: Any, key_path: KeyPath, defaults_root: Dict[str, Any]
) -> str:
    tag = "user" if _is_overridden(value, key_path, defaults_root) else "default"
    display_value = _display_value(value, key_path)
    return _truncate_label(f"{key} = {display_value}  ({tag})")


def _leaf_label_fn(
    node: Dict[str, Any],
    key: str,
    key_path: KeyPath,
    defaults_root: Dict[str, Any],
) -> Callable[[], str]:
    def _label() -> str:
        return _leaf_label(key, node[key], key_path, defaults_root)

    return _label


def _description_lines(menu: Menu, item: Item, width: int) -> List[str]:
    """The description of ``item``, each of its lines wrapped to ``width``."""
    description = menu.descriptions.get(item.key_path, "") if item.key_path else ""
    return [
        wrapped
        for line in description.splitlines()
        for wrapped in textwrap.wrap(line, width) or [""]
    ]


def _render_frame(term: "blessed.Terminal", menu: Menu) -> str:
    """Build one full-screen frame for ``menu`` using the terminal's current size."""
    width = term.width or (FALLBACK_LABEL_WIDTH + LABEL_COLUMN + 2)
    height = term.height or 24

    lines: List[str] = [term.reverse(menu.title), term.bold(menu.subtitle), ""]
    header_rows = len(lines)
    footer_rows = 1
    descriptions = [
        _description_lines(menu, item, max(width - LABEL_COLUMN, 10))
        for item in menu.items
    ]
    # Sized for the whole menu, so the list keeps its height as the selection moves.
    description_rows = min(
        max([DESCRIPTION_LINES] + [len(lines) for lines in descriptions]),
        max(height // 2, DESCRIPTION_LINES),
    )
    reserved_below_items = 1 + description_rows + footer_rows
    available = max(height - header_rows - reserved_below_items, 1)

    top = 0
    if menu.items:
        if menu.current_option >= top + available:
            top = menu.current_option - available + 1
        top = max(0, min(top, max(0, len(menu.items) - available)))
    visible = menu.items[top : top + available]

    for offset, item in enumerate(visible):
        index = top + offset
        label = _truncate_label(item.text)
        lines.append(term.reverse(label) if index == menu.current_option else label)
    while len(lines) < header_rows + available:
        lines.append("")

    lines.append("")
    desc_lines = descriptions[menu.current_option] if menu.items else []
    for i in range(description_rows):
        lines.append(desc_lines[i] if i < len(desc_lines) else "")

    lines.append("↑/↓ Move  Enter Select  Esc/← Back  q Quit")

    return term.home + term.clear + "\r\n".join(lines)


def _draw(term: "blessed.Terminal", menu: Menu) -> None:
    term.stream.write(_render_frame(term, menu))
    term.stream.flush()


def _prompt_text(prompt: str, initial: str, secret: bool = False) -> Optional[str]:
    """Show a single-line text prompt pre-filled with ``initial``.

    Returns the edited text, or None if the user cancelled with Esc.
    """
    term = _ACTIVE_TERM
    assert term is not None
    buf = list(initial)
    cancelled = False
    while True:
        frame = term.home + term.clear
        frame += term.bold(prompt) + "\r\n\r\n"
        frame += ("*" * len(buf)) if secret else "".join(buf)
        term.stream.write(frame)
        term.stream.flush()

        key = term.inkey()
        if key.code == term.KEY_ESCAPE:
            cancelled = True
            break
        if key.code == term.KEY_ENTER or key in ("\n", "\r"):
            break
        if key.code in (term.KEY_BACKSPACE, term.KEY_DELETE) or key in (
            "\x7f",
            "\x08",
        ):
            if buf:
                buf.pop()
            continue
        if key and not key.is_sequence:
            buf.append(str(key))

    if cancelled:
        return None
    return "".join(buf)


def _prompt_choice(
    prompt: str,
    choices: List[Tuple[Any, str]],
    current: Any,
    key_path: Optional[KeyPath] = None,
    descriptions: Optional[Dict[KeyPath, str]] = None,
) -> Optional[Any]:
    """The value of the (value, label) choice the user picks, or None on Esc."""
    term = _ACTIVE_TERM
    assert term is not None
    values = [value for value, _ in choices]
    menu = Menu(prompt, "Enter to choose, Esc to cancel.", descriptions)
    menu.items = [Item(label, key_path=key_path) for _, label in choices]
    menu.current_option = values.index(current) if current in values else 0
    redraw = True
    while True:
        if redraw:
            _draw(term, menu)
            redraw = False
        key = term.inkey(timeout=0.3)
        if not key:
            continue
        if key.code in (term.KEY_LEFT, term.KEY_ESCAPE):
            return None
        if key.code in (term.KEY_ENTER, term.KEY_RIGHT) or key in ("\n", "\r"):
            return values[menu.current_option]
        if key.code == term.KEY_UP:
            menu.current_option = (menu.current_option - 1) % len(values)
            redraw = True
        elif key.code == term.KEY_DOWN:
            menu.current_option = (menu.current_option + 1) % len(values)
            redraw = True


def _confirm_restore(label: str) -> bool:
    """Ask the user to type "yes" before restoring defaults for ``label``.

    Reuses the text-entry prompt rather than adding a separate yes/no widget:
    this is a destructive action (it discards user overrides), so it shouldn't be
    a single accidental keypress away.
    """
    answer = _prompt_text(f"Type 'yes' to restore defaults for '{label}':", "")
    return answer.strip().lower() == "yes" if answer else False


def _validate_scalar(
    key_path: KeyPath, current: Any, text: str
) -> Tuple[Any, Optional[str]]:
    """Convert ``text`` to the type of ``current`` or return an error."""
    value: Any = text
    if isinstance(current, int):
        try:
            value = int(text)
        except ValueError:
            return None, f"'{text}' is not a valid integer"
    elif isinstance(current, float):
        try:
            value = float(text)
        except ValueError:
            return None, f"'{text}' is not a valid number"

    choices = CHOICES.get(key_path)
    if choices is not None:
        match = next((c for c in choices if str(c).lower() == str(value).lower()), None)
        if match is None:
            return None, f"must be one of: {', '.join(map(str, choices))}"
        value = match
    min_value = MIN_VALUES.get(key_path)
    if min_value is not None and value < min_value:
        return None, f"must be at least {min_value}"
    return value, None


def _edit_scalar(
    node: Dict[str, Any],
    key: str,
    key_path: KeyPath,
    descriptions: Optional[Dict[KeyPath, str]] = None,
) -> None:
    current = node[key]
    choices = CHOICES.get(key_path)
    if choices is not None:
        new_value = _prompt_choice(
            f"Edit {key}:",
            [(option, str(option)) for option in choices],
            current,
            key_path=key_path,
            descriptions=descriptions,
        )
        if new_value is None:
            return
    else:
        text = "" if _is_sensitive_field(key_path) else str(current)
        prompt = f"Edit {key}:"
        while True:
            new_text = _prompt_text(prompt, text, secret=_is_sensitive_field(key_path))
            if new_text is None:
                return
            new_value, error = _validate_scalar(key_path, current, new_text)
            if error is None:
                break
            # Re-prompt with the rejected text and the reason, rather than silently
            # discarding the edit or persisting a value that breaks later runs.
            text = new_text
            prompt = f"Edit {key}:  [invalid: {error}]"

    node[key] = new_value
    update_user_config(key_path, new_value)


def _toggle_action_fn(
    node: Dict[str, Any], key: str, key_path: KeyPath
) -> Callable[[], None]:
    def _toggle() -> None:
        new_value = not node[key]
        node[key] = new_value
        update_user_config(key_path, new_value)

    return _toggle


def _scalar_edit_action_fn(
    node: Dict[str, Any],
    key: str,
    key_path: KeyPath,
    descriptions: Optional[Dict[KeyPath, str]] = None,
) -> Callable[[], None]:
    def _edit() -> None:
        _edit_scalar(node, key, key_path, descriptions)

    return _edit


def _name_choice(key_path: KeyPath) -> Optional[Tuple[KeyPath, str]]:
    """The NAME_CHOICES entry for the option at ``key_path``, if any."""
    for pattern, choice in NAME_CHOICES.items():
        if len(pattern) == len(key_path) and all(
            part in ("*", key) for part, key in zip(pattern, key_path)
        ):
            return choice
    return None


def _choose_name(key_path: KeyPath, current: str) -> Optional[str]:
    """The name the user picks for ``key_path`` ("" for none), or None on Esc."""
    choice = _name_choice(key_path)
    assert choice is not None
    names_path, empty_uses = choice
    # Every edit is saved at once, so the saved config also lists the names
    # added earlier in this session.
    _, names = _get_at_path(parse_config(), names_path)
    choices = [("", f"(empty: use {empty_uses})")]
    choices += [(name, name) for name in names or {}]
    return _prompt_choice(f"{'.'.join(key_path)}:", choices, current)


def _name_choice_action_fn(
    node: Dict[str, Any], key: str, key_path: KeyPath
) -> Callable[[], None]:
    def _choose() -> None:
        name = _choose_name(key_path, node[key])
        if name is None:
            return
        node[key] = name
        update_user_config(key_path, name)

    return _choose


def _build_leaf_item(
    node: Dict[str, Any],
    key: str,
    key_path: KeyPath,
    defaults_root: Dict[str, Any],
    descriptions: Optional[Dict[KeyPath, str]] = None,
) -> Item:
    label_fn = _leaf_label_fn(node, key, key_path, defaults_root)
    value = node[key]
    if isinstance(value, bool):
        action = _toggle_action_fn(node, key, key_path)
    elif isinstance(value, str) and _name_choice(key_path):
        action = _name_choice_action_fn(node, key, key_path)
    else:
        action = _scalar_edit_action_fn(node, key, key_path, descriptions)
    return Item(label_fn, action=action, key_path=key_path)


def _delete_item_action_fn(
    submenu: Menu,
    node: Dict[str, Any],
    key: str,
    key_path: KeyPath,
    defaults_root: Dict[str, Any],
    index: int,
    item_value: Any,
) -> Callable[[], None]:
    def _delete() -> None:
        answer = _prompt_text(f"Type 'delete' to remove '{item_value}':", "")
        if not answer or answer.strip().lower() != "delete":
            return
        values = node[key]
        if 0 <= index < len(values):
            del values[index]
            update_user_config(key_path, values)
            _populate_list_submenu(submenu, node, key, key_path, defaults_root)

    return _delete


def _add_item_action_fn(
    submenu: Menu,
    node: Dict[str, Any],
    key: str,
    key_path: KeyPath,
    defaults_root: Dict[str, Any],
) -> Callable[[], None]:
    def _add() -> None:
        new_value = _prompt_text(f"New value for {key}:", "")
        if new_value:
            node[key].append(new_value)
            update_user_config(key_path, node[key])
            _populate_list_submenu(submenu, node, key, key_path, defaults_root)

    return _add


def _restore_list_action_fn(
    submenu: Menu,
    node: Dict[str, Any],
    key: str,
    key_path: KeyPath,
    defaults_root: Dict[str, Any],
) -> Callable[[], None]:
    def _restore() -> None:
        if not _confirm_restore(key):
            return
        reset_user_config(key_path)
        found, default_value = _get_at_path(defaults_root, key_path)
        node[key] = copy.deepcopy(default_value) if found else []
        _populate_list_submenu(submenu, node, key, key_path, defaults_root)

    return _restore


def _list_item_label_fn(index: int, item_value: Any) -> Callable[[], str]:
    def _label() -> str:
        return _truncate_label(f"[{index}] {item_value}  (press Enter to delete)")

    return _label


def _populate_list_submenu(
    submenu: Menu,
    node: Dict[str, Any],
    key: str,
    key_path: KeyPath,
    defaults_root: Dict[str, Any],
) -> None:
    submenu.items = []
    for index, item_value in enumerate(node[key]):
        delete_action = _delete_item_action_fn(
            submenu, node, key, key_path, defaults_root, index, item_value
        )
        label_fn = _list_item_label_fn(index, item_value)
        submenu.items.append(Item(label_fn, action=delete_action, key_path=key_path))
    add_action = _add_item_action_fn(submenu, node, key, key_path, defaults_root)
    submenu.items.append(Item("Add new item...", action=add_action, key_path=key_path))
    restore_action = _restore_list_action_fn(
        submenu, node, key, key_path, defaults_root
    )
    submenu.items.append(
        Item("Restore Defaults", action=restore_action, key_path=key_path)
    )
    submenu.clamp_selection()


def _build_list_item(
    node: Dict[str, Any],
    key: str,
    key_path: KeyPath,
    defaults_root: Dict[str, Any],
    descriptions: Dict[KeyPath, str],
) -> Item:
    label_fn = _leaf_label_fn(node, key, key_path, defaults_root)
    submenu = Menu(
        key,
        "Select an item to delete, or 'Add new item...' to append.",
        descriptions,
    )
    _populate_list_submenu(submenu, node, key, key_path, defaults_root)
    return Item(label_fn, submenu=submenu, key_path=key_path)


def _prompt_map_key(key: str, existing: Dict[str, Any]) -> Optional[str]:
    prompt = f"New key for {key}:"
    while True:
        new_key = _prompt_text(prompt, "")
        if not new_key or not new_key.strip():
            return None
        new_key = new_key.strip()
        if new_key not in existing:
            return new_key
        prompt = f"{new_key!r} already exists. Choose a different key for {key}:"


def _add_map_item_action_fn(
    submenu: Menu,
    node: Dict[str, Any],
    key: str,
    key_path: KeyPath,
    defaults_root: Dict[str, Any],
    descriptions: Dict[KeyPath, str],
) -> Callable[[], None]:
    def _add() -> None:
        new_key = _prompt_map_key(key, node[key])
        if new_key is None:
            return
        entry = copy.deepcopy(MAP_ENTRY_DEFAULTS[key_path])
        for field in MAP_ENTRY_FIELDS[key_path]:
            field_path = key_path + (new_key, field)
            if _name_choice(field_path):
                value = _choose_name(field_path, "")
            else:
                value = _prompt_text(
                    f"{field} for {new_key}:",
                    "",
                    secret=_is_sensitive_field(field_path),
                )
            if value is None:
                return
            entry[field] = value
        node[key][new_key] = entry
        update_user_config(key_path + (new_key,), entry)
        _populate_map_submenu(submenu, node, key, key_path, defaults_root, descriptions)

    return _add


def _reset_mapping_entry(
    node: Dict[str, Any],
    key: str,
    entry_key: str,
    key_path: KeyPath,
    defaults_root: Dict[str, Any],
) -> None:
    entry_path = key_path + (entry_key,)
    reset_user_config(entry_path)
    found, default_entry = _get_at_path(defaults_root, entry_path)
    if found:
        node[key][entry_key] = copy.deepcopy(default_entry)
    else:
        node[key].pop(entry_key, None)


def _delete_map_entry_action_fn(
    submenu: Menu,
    node: Dict[str, Any],
    key: str,
    key_path: KeyPath,
    defaults_root: Dict[str, Any],
    descriptions: Dict[KeyPath, str],
    entry_key: str,
) -> Callable[[], bool]:
    def _delete() -> bool:
        answer = _prompt_text(f"Type 'delete' to remove '{entry_key}':", "")
        if not answer or answer.strip().lower() != "delete":
            return False
        _reset_mapping_entry(node, key, entry_key, key_path, defaults_root)
        _populate_map_submenu(submenu, node, key, key_path, defaults_root, descriptions)
        return True

    return _delete


def _restore_map_action_fn(
    submenu: Menu,
    node: Dict[str, Any],
    key: str,
    key_path: KeyPath,
    defaults_root: Dict[str, Any],
    descriptions: Dict[KeyPath, str],
) -> Callable[[], None]:
    def _restore() -> None:
        if not _confirm_restore(key):
            return
        reset_user_config(key_path)
        found, default_value = _get_at_path(defaults_root, key_path)
        node[key] = copy.deepcopy(default_value) if found else {}
        _populate_map_submenu(submenu, node, key, key_path, defaults_root, descriptions)

    return _restore


def _populate_map_submenu(
    submenu: Menu,
    node: Dict[str, Any],
    key: str,
    key_path: KeyPath,
    defaults_root: Dict[str, Any],
    descriptions: Dict[KeyPath, str],
) -> None:
    submenu.items = []
    for child_key, child_value in node[key].items():
        child_path = key_path + (child_key,)
        if isinstance(child_value, dict):
            for field, default_value in MAP_ENTRY_DEFAULTS[key_path].items():
                child_value.setdefault(field, copy.deepcopy(default_value))
            label_fn = _leaf_label_fn(node[key], child_key, child_path, defaults_root)
            entry_menu = _build_menu(
                child_value, defaults_root, child_path, child_key, descriptions
            )
            entry_menu.items.append(
                Item(
                    "Delete this entry...",
                    action=_delete_map_entry_action_fn(
                        submenu,
                        node,
                        key,
                        key_path,
                        defaults_root,
                        descriptions,
                        child_key,
                    ),
                    key_path=child_path,
                )
            )
            item = Item(label_fn, submenu=entry_menu, key_path=child_path)
        else:
            # An old-style "model: display name" entry, which has no submenu to
            # build; Restore Defaults clears it.
            item = _build_leaf_item(
                node[key], child_key, child_path, defaults_root, descriptions
            )
        submenu.items.append(item)
    add_action = _add_map_item_action_fn(
        submenu, node, key, key_path, defaults_root, descriptions
    )
    submenu.items.append(Item("Add new item...", action=add_action, key_path=key_path))
    restore_action = _restore_map_action_fn(
        submenu, node, key, key_path, defaults_root, descriptions
    )
    submenu.items.append(
        Item("Restore Defaults", action=restore_action, key_path=key_path)
    )
    submenu.clamp_selection()


def _build_map_item(
    node: Dict[str, Any],
    key: str,
    key_path: KeyPath,
    defaults_root: Dict[str, Any],
    descriptions: Dict[KeyPath, str],
) -> Item:
    label_fn = _leaf_label_fn(node, key, key_path, defaults_root)
    submenu = Menu(
        key,
        "Select an item to edit, or 'Add new item...' to append.",
        descriptions,
    )
    _populate_map_submenu(submenu, node, key, key_path, defaults_root, descriptions)
    return Item(label_fn, submenu=submenu, key_path=key_path)


def _add_string_map_item_action_fn(
    submenu: Menu,
    node: Dict[str, Any],
    key: str,
    key_path: KeyPath,
    defaults_root: Dict[str, Any],
    descriptions: Dict[KeyPath, str],
) -> Callable[[], None]:
    def _add() -> None:
        new_key = _prompt_map_key(key, node[key])
        if new_key is None:
            return
        value_path = key_path + (new_key,)
        value = _prompt_text(
            f"Value for {new_key}:", "", secret=_is_sensitive_field(value_path)
        )
        if value is None:
            return
        node[key][new_key] = value
        update_user_config(value_path, value)
        _populate_string_map_submenu(
            submenu, node, key, key_path, defaults_root, descriptions
        )

    return _add


def _delete_string_map_item_action_fn(
    submenu: Menu,
    node: Dict[str, Any],
    key: str,
    key_path: KeyPath,
    defaults_root: Dict[str, Any],
    descriptions: Dict[KeyPath, str],
    entry_key: str,
) -> Callable[[], bool]:
    def _delete() -> bool:
        answer = _prompt_text(f"Type 'delete' to remove '{entry_key}':", "")
        if not answer or answer.strip().lower() != "delete":
            return False
        _reset_mapping_entry(node, key, entry_key, key_path, defaults_root)
        _populate_string_map_submenu(
            submenu, node, key, key_path, defaults_root, descriptions
        )
        return True

    return _delete


def _restore_string_map_action_fn(
    submenu: Menu,
    node: Dict[str, Any],
    key: str,
    key_path: KeyPath,
    defaults_root: Dict[str, Any],
    descriptions: Dict[KeyPath, str],
) -> Callable[[], None]:
    def _restore() -> None:
        if not _confirm_restore(key):
            return
        reset_user_config(key_path)
        found, default_value = _get_at_path(defaults_root, key_path)
        node[key] = copy.deepcopy(default_value) if found else {}
        _populate_string_map_submenu(
            submenu, node, key, key_path, defaults_root, descriptions
        )

    return _restore


def _populate_string_map_submenu(
    submenu: Menu,
    node: Dict[str, Any],
    key: str,
    key_path: KeyPath,
    defaults_root: Dict[str, Any],
    descriptions: Dict[KeyPath, str],
) -> None:
    submenu.items = []
    for entry_key in node[key]:
        entry_path = key_path + (entry_key,)
        entry_menu = Menu(
            entry_key,
            "Edit the value or delete this entry.",
            descriptions,
        )
        entry_menu.items.append(
            _build_leaf_item(
                node[key], entry_key, entry_path, defaults_root, descriptions
            )
        )
        entry_menu.items.append(
            Item(
                "Delete this entry...",
                action=_delete_string_map_item_action_fn(
                    submenu,
                    node,
                    key,
                    key_path,
                    defaults_root,
                    descriptions,
                    entry_key,
                ),
                key_path=entry_path,
            )
        )
        submenu.items.append(
            Item(
                _leaf_label_fn(node[key], entry_key, entry_path, defaults_root),
                submenu=entry_menu,
                key_path=entry_path,
            )
        )
    submenu.items.append(
        Item(
            "Add new item...",
            action=_add_string_map_item_action_fn(
                submenu, node, key, key_path, defaults_root, descriptions
            ),
            key_path=key_path,
        )
    )
    submenu.items.append(
        Item(
            "Restore Defaults",
            action=_restore_string_map_action_fn(
                submenu, node, key, key_path, defaults_root, descriptions
            ),
            key_path=key_path,
        )
    )
    submenu.clamp_selection()


def _build_string_map_item(
    node: Dict[str, Any],
    key: str,
    key_path: KeyPath,
    defaults_root: Dict[str, Any],
    descriptions: Dict[KeyPath, str],
) -> Item:
    label_fn = _leaf_label_fn(node, key, key_path, defaults_root)
    submenu = Menu(
        key,
        "Select an item to edit or delete, or 'Add new item...' to append.",
        descriptions,
    )
    _populate_string_map_submenu(
        submenu, node, key, key_path, defaults_root, descriptions
    )
    return Item(label_fn, submenu=submenu, key_path=key_path)


def _restore_section_action_fn(
    menu: Menu,
    node: Dict[str, Any],
    key_path: KeyPath,
    defaults_root: Dict[str, Any],
    descriptions: Dict[KeyPath, str],
) -> Callable[[], None]:
    def _restore() -> None:
        if not _confirm_restore(menu.title):
            return
        reset_user_config(key_path)
        found, default_value = _get_at_path(defaults_root, key_path)
        node.clear()
        node.update(copy.deepcopy(default_value) if found else {})
        _populate_section_menu(menu, node, key_path, defaults_root, descriptions)

    return _restore


def _populate_section_menu(
    menu: Menu,
    node: Dict[str, Any],
    key_path: KeyPath,
    defaults_root: Dict[str, Any],
    descriptions: Dict[KeyPath, str],
) -> None:
    menu.items = []
    for key, value in node.items():
        child_path = key_path + (key,)
        if child_path in HIDDEN_FIELDS:
            continue
        if isinstance(value, dict) and child_path in MAP_ENTRY_FIELDS:
            menu.items.append(
                _build_map_item(node, key, child_path, defaults_root, descriptions)
            )
        elif isinstance(value, dict) and _is_string_map(child_path):
            menu.items.append(
                _build_string_map_item(
                    node, key, child_path, defaults_root, descriptions
                )
            )
        elif isinstance(value, dict):
            submenu = _build_menu(value, defaults_root, child_path, key, descriptions)
            menu.items.append(Item(key, submenu=submenu, key_path=child_path))
        elif isinstance(value, list):
            menu.items.append(
                _build_list_item(node, key, child_path, defaults_root, descriptions)
            )
        else:
            menu.items.append(
                _build_leaf_item(node, key, child_path, defaults_root, descriptions)
            )
    restore_action = _restore_section_action_fn(
        menu, node, key_path, defaults_root, descriptions
    )
    menu.items.append(
        Item("Restore Defaults", action=restore_action, key_path=key_path)
    )
    menu.clamp_selection()


def _build_menu(
    node: Dict[str, Any],
    defaults_root: Dict[str, Any],
    key_path: KeyPath,
    title: str,
    descriptions: Dict[KeyPath, str],
) -> Menu:
    menu = Menu(title, "Use arrow keys and Enter to browse and edit.", descriptions)
    _populate_section_menu(menu, node, key_path, defaults_root, descriptions)
    return menu


def _run_menu(term: "blessed.Terminal", root_menu: Menu) -> None:
    stack: List[Menu] = [root_menu]
    last_size = None
    redraw = True
    while stack:
        menu = stack[-1]
        menu.clamp_selection()
        current_size = (term.width, term.height)
        if redraw or current_size != last_size:
            _draw(term, menu)
            redraw = False
            last_size = current_size

        key = term.inkey(timeout=0.3)
        if not key:
            continue

        if key.code == term.KEY_UP:
            if menu.items:
                menu.current_option = (menu.current_option - 1) % len(menu.items)
        elif key.code == term.KEY_DOWN:
            if menu.items:
                menu.current_option = (menu.current_option + 1) % len(menu.items)
        elif key.code == term.KEY_ENTER or key in ("\n", "\r"):
            if menu.items:
                item = menu.items[menu.current_option]
                if item.submenu is not None:
                    stack.append(item.submenu)
                elif item.action is not None:
                    if item.action() is True and len(stack) > 1:
                        stack.pop()
        elif key.code == term.KEY_RIGHT:
            if menu.items:
                item = menu.items[menu.current_option]
                if item.submenu is not None:
                    stack.append(item.submenu)
        elif key.code in (term.KEY_LEFT, term.KEY_ESCAPE):
            # Left/Escape go back a level; at the root there's no level to go
            # back to, so treat it as a no-op rather than popping the last
            # menu off the stack (which would end the loop and silently quit).
            if len(stack) > 1:
                stack.pop()
        elif key.lower() == "q":
            stack.clear()
        redraw = True


def run_config_editor() -> None:
    global _ACTIVE_TERM

    merged_config = parse_config()
    default_config = read_from_config(DEFAULT_CONFIG_PATH)
    descriptions = _parse_descriptions(DEFAULT_CONFIG_PATH)
    menu = _build_menu(
        merged_config, default_config, (), "PatchWise Configuration", descriptions
    )

    term = blessed.Terminal()
    _ACTIVE_TERM = term
    try:
        with term.fullscreen(), term.cbreak(), term.hidden_cursor():
            _run_menu(term, menu)
    finally:
        _ACTIVE_TERM = None
