# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause

import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from docker.errors import DockerException
from urllib3.exceptions import ProtocolError


@pytest.fixture
def grep_agent(tmp_path, monkeypatch):
    from patchwise.utils import config

    monkeypatch.setattr(config, "USER_CONFIG_PATH", tmp_path / "patchwise_config.yaml")

    from patchwise.docker import DockerExecResult, DockerManager
    from patchwise.patch_review.ai_agent.agent import Agent

    workspace = tmp_path / "kernel"
    workspace.mkdir()
    (workspace / "open.c").touch()
    (workspace / "docs").mkdir()

    manager = Mock(spec=DockerManager)
    manager.kernel_dir = workspace
    manager._git_workdir = str(workspace)
    manager.commit_sha = "abcdef"
    manager.git_subdir = ""
    manager.exec_command.return_value = DockerExecResult(0, b"", b"")
    agent = Agent(str(workspace), manager, docs_subdir="", ts_cache=Mock())

    def run_locally(command, cwd=None):
        result = subprocess.run(command, cwd=cwd, capture_output=True, check=False)
        return DockerExecResult(result.returncode, result.stdout, result.stderr)

    manager.exec_command.side_effect = run_locally
    agent._log_tool_call = Mock()
    agent._ts_index.rg = Mock(
        return_value=SimpleNamespace(exit_code=0, stdout="", stderr="", sha_by_rel={})
    )
    agent._ts_index.constructs_in_files = Mock(return_value={})
    return agent


@pytest.mark.parametrize(
    "argument,path,retry",
    [
        ("file", " open.c", "open.c"),
        ("path", "open.c ", "open.c"),
        ("file", " docs/ ", "docs/"),
    ],
    ids=["leading-space", "trailing-space-alias", "directory"],
)
def test_grep_suggests_retry_when_all_paths_are_skipped(
    grep_agent, argument, path, retry
):
    result = grep_agent.dispatch_tool("grep", {"pattern": "needle", argument: [path]})

    assert result["ok"] is False
    assert "surrounding whitespace" in result["error"]
    assert repr(path) in result["error"]
    assert repr(retry) in result["error"]
    grep_agent._ts_index.rg.assert_not_called()


@pytest.mark.parametrize("count_only", [False, True], ids=["hits", "count"])
def test_grep_suggests_skipped_path_without_searching_it(grep_agent, count_only):
    workspace = grep_agent.docker_manager.kernel_dir
    hit = workspace / "docs/schema.yaml"
    hit.touch()
    grep_agent._ts_index.rg.return_value.stdout = (
        f"{hit}:1" if count_only else f"{hit}:1:needle"
    )

    result = grep_agent.dispatch_tool(
        "grep",
        {
            "pattern": "needle",
            "file": ["docs", " open.c ", "missing.c"],
            "glob": "*.yaml",
            "count_only": count_only,
        },
    )

    assert result["ok"] is True
    assert result["skipped_paths"] == [" open.c ", "missing.c"]
    assert result["path_suggestions"] == {" open.c ": "open.c"}
    args = grep_agent._ts_index.rg.call_args.args[0]
    assert "*.yaml" in args
    assert args[args.index("-e") + 2 :] == [str(workspace / "docs")]
    if count_only:
        assert result["count"] == 1
    else:
        assert [hit["path"] for hit in result["result"]] == ["docs/schema.yaml"]


def test_grep_keeps_hits_when_a_suggested_path_has_a_symlink_loop(grep_agent):
    workspace = grep_agent.docker_manager.kernel_dir
    (workspace / "loop").symlink_to("loop")
    grep_agent._ts_index.rg.return_value.stdout = f"{workspace / 'open.c'}:1:needle"

    result = grep_agent.dispatch_tool(
        "grep",
        {"pattern": "needle", "file": ["open.c", " loop ", " docs "]},
    )

    assert result["ok"] is True
    assert [hit["path"] for hit in result["result"]] == ["open.c"]
    assert result["skipped_paths"] == [" loop ", " docs "]
    assert result["path_suggestions"] == {" docs ": "docs"}


@pytest.mark.parametrize(
    "error_type", [DockerException, TimeoutError, ProtocolError, RuntimeError]
)
def test_grep_keeps_hits_when_docker_cannot_check_a_suggestion(grep_agent, error_type):
    manager = grep_agent.docker_manager
    workspace = manager.kernel_dir
    candidate = workspace / "unavailable.c"
    candidate.touch()
    exec_on_disk = manager.exec_command.side_effect

    def exec_with_failed_check(command, cwd=None):
        if command[-1] == str(candidate):
            raise error_type("Docker disconnected while checking the candidate")
        return exec_on_disk(command, cwd=cwd)

    manager.exec_command.side_effect = exec_with_failed_check
    grep_agent._ts_index.rg.return_value.stdout = f"{workspace / 'open.c'}:1:needle"

    result = grep_agent.dispatch_tool(
        "grep",
        {"pattern": "needle", "file": ["open.c", " unavailable.c ", " docs "]},
    )

    assert result["ok"] is True
    assert [hit["path"] for hit in result["result"]] == ["open.c"]
    assert result["skipped_paths"] == [" unavailable.c ", " docs "]
    assert result["path_suggestions"] == {" docs ": "docs"}


def test_grep_prefers_existing_literal_path(grep_agent):
    literal = grep_agent.docker_manager.kernel_dir / "open.c "
    literal.touch()

    result = grep_agent.dispatch_tool(
        "grep", {"pattern": "needle", "file": [literal.name], "count_only": True}
    )

    assert result == {"ok": True, "count": 0}
    assert grep_agent._ts_index.rg.call_args.args[0][-1] == str(literal)


@pytest.mark.parametrize(
    "path", [" absent.c ", " ", " ../outside.c ", " a/ ", " b/ ", " / "]
)
def test_grep_suppresses_unusable_path_suggestions(grep_agent, path):
    (grep_agent.docker_manager.kernel_dir.parent / "outside.c").touch()

    result = grep_agent.dispatch_tool("grep", {"pattern": "needle", "file": [path]})

    assert result["ok"] is False
    assert "file not found" in result["error"]
    assert "surrounding whitespace" not in result["error"]
    grep_agent._ts_index.rg.assert_not_called()
