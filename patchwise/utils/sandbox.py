# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause

"""Cross-process-safe writers for shared files under SANDBOX_PATH."""

import fcntl
import json
import os
import tempfile
from pathlib import Path
from typing import Any


def append_line_locked(path: Path, line: str) -> None:
    """Append `line` to `path` under an exclusive advisory file lock."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        f.write(line)
        f.flush()


def _read_json_list(path: Path) -> list:
    try:
        data = json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return []
    return data if isinstance(data, list) else [data]


def _atomic_write_text(path: Path, content: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(content)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def append_json_list(path: Path, entry: Any) -> None:
    """Append `entry` to a JSON-list file at `path` safely across processes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(f"{path.name}.lock")
    with open(lock_path, "a") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        existing = _read_json_list(path)
        existing.append(entry)
        _atomic_write_text(path, json.dumps(existing, indent=2))
