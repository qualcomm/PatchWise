# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause

from typing import Dict, List

from patchwise.utils.config import ai_models


def get_model_name(model: str) -> str:
    """The name of the `ai.models` entry for `model`, or `model` itself."""
    names = (name for name, config in ai_models().items() if config.model == model)
    return next(names, model)


def format_models_used(agents: Dict[str, str]) -> str:
    """The reply header's model credit, given each agent's role and model:
    "(using <model>)." when they all match, otherwise "using:" and one
    "- <roles>: <model>" line per model."""
    roles_by_model: Dict[str, List[str]] = {}
    for role, model in agents.items():
        roles_by_model.setdefault(get_model_name(model), []).append(role)
    if len(roles_by_model) == 1:
        (model,) = roles_by_model
        return f"(using {model})."
    lines = [
        f"- {', '.join(roles)}: {model}" for model, roles in roles_by_model.items()
    ]
    return "using:\n" + "\n".join(lines)
