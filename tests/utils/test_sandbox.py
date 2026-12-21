# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause

"""Tests for parallel-safe sandbox file isolation and locking."""

import json
import multiprocessing
from pathlib import Path

from patchwise.patch_review.ai_agent import agent as agent_module
from patchwise.patch_review.ai_agent.agent import Agent
from patchwise.utils.sandbox import append_json_list


def _worker_append(path_str: str, worker_id: int, count: int) -> None:
    path = Path(path_str)
    for i in range(count):
        append_json_list(path, {"worker": worker_id, "seq": i})


def test_append_json_list_preserves_all_entries_across_processes(tmp_path):
    obs = tmp_path / "ai_code_review" / "observability.json"
    ctx = multiprocessing.get_context("spawn")
    procs = [
        ctx.Process(target=_worker_append, args=(str(obs), wid, 10)) for wid in range(4)
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=30)
        assert p.exitcode == 0

    data = json.loads(obs.read_text())
    assert len(data) == 40
    assert {(d["worker"], d["seq"]) for d in data} == {
        (w, i) for w in range(4) for i in range(10)
    }


def test_agent_scratch_paths_are_scoped_by_pid(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_module, "SANDBOX_PATH", tmp_path)
    monkeypatch.setattr(agent_module.os, "getpid", lambda: 1001)
    p1 = (
        Agent.findings_path_for("exec:t1"),
        Agent.verdicts_path_for("fp-filter"),
        Agent.tasks_path_for("engineer"),
    )
    monkeypatch.setattr(agent_module.os, "getpid", lambda: 2002)
    p2 = (
        Agent.findings_path_for("exec:t1"),
        Agent.verdicts_path_for("fp-filter"),
        Agent.tasks_path_for("engineer"),
    )
    assert all(a != b for a, b in zip(p1, p2))
    assert all(p.parent == tmp_path.resolve() for p in (*p1, *p2))
