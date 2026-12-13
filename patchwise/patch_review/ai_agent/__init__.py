# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause

import argparse
from typing import Dict

from .agent import Agent


def add_ai_arguments(
    parser_or_group: argparse.ArgumentParser | argparse._ArgumentGroup,
    config: Dict,
):
    ai = config.get("ai", {})

    parser_or_group.add_argument(
        "--model",
        default=ai.get("model") or Agent.model,
        help="The AI model to use for review. (default: %(default)s)",
    )
    parser_or_group.add_argument(
        "--provider",
        default=ai.get("provider") or Agent.api_base,
        help="The base URL for the AI model API. (default: %(default)s)",
    )
    parser_or_group.add_argument(
        "--reasoning-effort",
        default=ai.get("reasoning_effort") or Agent.reasoning_effort,
        help="Reasoning-effort hint for reasoning models, e.g. low/medium/"
        "high. Unset uses the model default.",
    )
    parser_or_group.add_argument(
        "--docs-dir",
        default=ai.get("docs_dir") or "",
        metavar="<path>",
        help="Directory that holds the kernel Documentation/ tree, relative to "
        "--repo-path, e.g. kernel_platform/common. Unset searches the "
        "workspace for it.",
    )
    parser_or_group.add_argument(
        "--additional-context",
        default="",
        help="Extra text injected into the AI Code Review prompt.",
    )


def apply_ai_args(args: argparse.Namespace, config: Dict) -> None:
    """
    Applies AI-related arguments to the AiReview class.
    This function is called after parsing command line arguments.
    """
    Agent.model = args.model
    Agent.api_base = args.provider
    Agent.reasoning_effort = args.reasoning_effort or None
    Agent.docs_dir = args.docs_dir.rstrip("/") or None
    Agent.api_key = config.get("ai", {}).get("api_key") or None
    Agent.extra_headers = config.get("ai", {}).get("extra_headers") or None
