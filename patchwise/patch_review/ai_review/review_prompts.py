# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause
"""Loaders for kernel review prompts."""

import os
from functools import cache
from pathlib import Path
from typing import Optional

AI_REVIEW_DIR = Path(__file__).resolve().parent
REVIEW_PROMPTS_PATH = AI_REVIEW_DIR.parents[2] / "thirdparty" / "review-prompts"
KERNEL_REVIEW_PROMPTS_PATH = REVIEW_PROMPTS_PATH / "kernel"
SUBSYSTEM_REVIEW_PROMPTS_PATH = KERNEL_REVIEW_PROMPTS_PATH / "subsystem"
_NON_GUIDE_FILES = frozenset({"subsystem.md", "subsystem-template.md"})


@cache
def list_subsystem_guides() -> tuple[str, ...]:
    """Return the sorted bare .md filenames of all subsystem review guides."""
    return tuple(
        sorted(
            p.name
            for p in SUBSYSTEM_REVIEW_PROMPTS_PATH.glob("*.md")
            if p.name not in _NON_GUIDE_FILES
        )
    )


@cache
def _load_subsystem_guide(safe_name: str) -> Optional[str]:
    """Read a subsystem guide's content, cached for the process lifetime."""
    if (
        os.path.basename(safe_name) != safe_name
        or not safe_name.endswith(".md")
        or safe_name in _NON_GUIDE_FILES
    ):
        return None
    try:
        with open(SUBSYSTEM_REVIEW_PROMPTS_PATH / safe_name, "r") as f:
            return f.read()
    except FileNotFoundError:
        return None


@cache
def _load_review_prompt(title: str, path: Path) -> str:
    """Read a review-prompts doc as a titled prompt section, cached like the
    subsystem guides."""
    with open(path, "r") as f:
        return f"## {title}:\n\n{f.read()}"


def get_technical_patterns() -> str:
    """The kernel failure taxonomy."""
    return _load_review_prompt(
        "Kernel Technical Patterns", KERNEL_REVIEW_PROMPTS_PATH / "technical-patterns.md"
    )


def get_false_positive_guide() -> str:
    """The prove-or-drop rubric for separating real issues from plausible ones."""
    return _load_review_prompt(
        "False Positive Guide", KERNEL_REVIEW_PROMPTS_PATH / "false-positive-guide.md"
    )


def get_subsystem_index() -> str:
    """The subsystem review guide index (which guides exist + their triggers)."""
    return _load_review_prompt(
        "Subsystem Review Guide Index", SUBSYSTEM_REVIEW_PROMPTS_PATH / "subsystem.md"
    )
