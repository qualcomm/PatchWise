# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause

"""Unit tests for parallel tool execution and the read-only `agent` tool."""

import io
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from rich.console import Console

from patchwise.docker import DockerExecResult, DockerManager, ReadOnlyDockerManager
from patchwise.patch_review.ai_agent.agent import Agent
from patchwise.patch_review.ai_agent.tool_definitions import (
    NAVIGATION_TOOLS,
    SUBSYSTEM_GUIDE_TOOLS,
    TOOLS,
)
from patchwise.patch_review.ai_review.ai_code_review import (
    AiCodeReview,
    FpFilter,
    ReviewAgent,
    Reviewer,
    Subagent,
)
from patchwise.ui import events
from patchwise.ui.dashboard import Dashboard
from patchwise.utils import config


def _make_docker_manager() -> Mock:
    dm = Mock(spec=DockerManager)
    dm.container_name = "test-container"
    dm.kernel_dir = Path("/home/patchwise/kernel")
    dm.build_dir = Path("/home/patchwise/build")
    dm.sandbox_path = Path("/home/patchwise")
    dm.repo_path = Path("/repo")
    dm.commit_sha = "deadbeef"
    dm.git_subdir = ""
    dm._git_workdir = str(dm.kernel_dir)
    dm.exec_command.return_value = DockerExecResult(0, b"", b"")
    dm.read_file.return_value = ""
    dm.as_readonly.side_effect = lambda: ReadOnlyDockerManager(dm)
    return dm


def _tool_call(call_id: str, name: str, args: dict) -> SimpleNamespace:
    return SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(name=name, arguments=json.dumps(args)),
    )


def _reply(content: str = "", tool_calls: list | None = None) -> SimpleNamespace:
    msg = SimpleNamespace(
        content=content,
        tool_calls=tool_calls,
        model_dump=lambda: {
            "role": "assistant",
            "content": content,
            **(
                {
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.function.name,
                                "arguments": tc.function.arguments,
                            },
                        }
                        for tc in tool_calls
                    ]
                }
                if tool_calls
                else {}
            ),
        },
    )
    return SimpleNamespace(
        choices=[SimpleNamespace(finish_reason="stop", message=msg)],
        usage=None,
    )


@pytest.fixture
def isolated_config(tmp_path, monkeypatch):
    path = tmp_path / "patchwise_config.yaml"
    monkeypatch.setattr(config, "USER_CONFIG_PATH", path)
    return path


def _make_agent(
    *,
    tools=("read_file", "grep", "bash", "record_finding", "record_verdict", "agent"),
    allowed_tools=None,
    max_parallel_subagents=2,
) -> Agent:
    dm = _make_docker_manager()
    return Agent(
        "/repo",
        dm,
        docs_subdir="",
        tools=tools,
        allowed_tools=allowed_tools,
        max_parallel_subagents=max_parallel_subagents,
        ts_cache=Mock(),
    )


def _make_reviewer(
    *,
    max_parallel_subagents: int = 2,
    allowed_tools=None,
    ctx_block: str = "\n## Additional context\nctx\n",
) -> Reviewer:
    dm = _make_docker_manager()
    commit = SimpleNamespace(
        hexsha="deadbeef", summary="test", stats=SimpleNamespace(files={})
    )
    fp_filter = FpFilter(
        "/repo",
        dm,
        commit,
        "commit msg",
        "diff --git a/a.c b/a.c\n+int x;\n",
        "",
        ctx_block,
        tools=ReviewAgent.REVIEW_TOOLS,
        allowed_tools=FpFilter.FP_FILTER_TOOLS,
        final_tool="record_verdict",
        ts_cache=Mock(),
    )
    if allowed_tools is None:
        allowed_tools = (
            Reviewer.EXEC_TOOLS
            if max_parallel_subagents > 0
            else [t for t in Reviewer.EXEC_TOOLS if t != "agent"]
        )
    return Reviewer(
        "/repo",
        dm,
        commit,
        "commit msg",
        "diff --git a/a.c b/a.c\n+int x;\n",
        "",
        ctx_block,
        fp_filter=fp_filter,
        tools=ReviewAgent.REVIEW_TOOLS,
        allowed_tools=allowed_tools,
        final_tool="record_finding",
        max_parallel_subagents=max_parallel_subagents,
        ts_cache=Mock(),
    )


def test_parallel_tools_run_concurrently_and_preserve_order(monkeypatch):
    agent = _make_agent(
        tools=("read_file", "grep", "bash"),
        allowed_tools=("read_file", "grep", "bash"),
        max_parallel_subagents=None,
    )
    barrier = threading.Barrier(3)

    def fake_dispatch(tool_id: str, args: dict) -> dict:
        barrier.wait(timeout=2)
        return {"ok": True, "tool": tool_id, "tag": args["tag"]}

    monkeypatch.setattr(agent, "dispatch_tool", fake_dispatch)
    monkeypatch.setattr(agent, "_log_tool_call", lambda *a, **kw: None)

    calls = [
        _tool_call("c1", "read_file", {"tag": "first"}),
        _tool_call("c2", "grep", {"tag": "second"}),
        _tool_call("c3", "bash", {"tag": "third"}),
    ]
    messages: list[dict] = []
    agent._dispatch_tool_calls(calls, messages)

    assert [m["tool_call_id"] for m in messages] == ["c1", "c2", "c3"]
    assert [json.loads(m["content"])["tag"] for m in messages] == [
        "first",
        "second",
        "third",
    ]


@pytest.mark.parametrize(
    "serial_tool", ["record_finding", "record_verdict", "write_file_str"]
)
def test_state_changing_tools_act_as_serial_barriers(
    monkeypatch, isolated_config, serial_tool
):
    agent = _make_agent(
        tools=("read_file", "grep", serial_tool),
        max_parallel_subagents=None,
    )
    trace: list[str] = []
    lock = threading.Lock()
    batch_barrier = threading.Barrier(2)

    def fake_dispatch(tool_id: str, args: dict) -> dict:
        label = args["label"]
        if tool_id in ("read_file", "grep"):
            batch_barrier.wait(timeout=2)
        with lock:
            trace.append(f"start:{label}")
        if tool_id == serial_tool:
            time.sleep(0.02)
        with lock:
            trace.append(f"end:{label}")
        return {"ok": True}

    monkeypatch.setattr(agent, "dispatch_tool", fake_dispatch)
    monkeypatch.setattr(agent, "_log_tool_call", lambda *a, **kw: None)

    calls = [
        _tool_call("1", "read_file", {"label": "before1"}),
        _tool_call("2", "grep", {"label": "before2"}),
        _tool_call("3", serial_tool, {"label": "serial1"}),
        _tool_call("4", serial_tool, {"label": "serial2"}),
        _tool_call("5", "read_file", {"label": "after1"}),
        _tool_call("6", "grep", {"label": "after2"}),
    ]
    messages: list[dict] = []
    agent._dispatch_tool_calls(calls, messages)

    assert [m["tool_call_id"] for m in messages] == ["1", "2", "3", "4", "5", "6"]
    assert trace.index("end:before1") < trace.index("start:serial1")
    assert trace.index("end:before2") < trace.index("start:serial1")
    assert trace.index("end:serial1") < trace.index("start:serial2")
    assert trace.index("end:serial2") < trace.index("start:after1")
    assert trace.index("end:serial2") < trace.index("start:after2")


@pytest.mark.parametrize("cap", [None, 0, -1])
def test_allowing_agent_requires_positive_max_parallel_subagents(cap):
    with pytest.raises(ValueError, match="max_parallel_subagents"):
        _make_agent(
            tools=("read_file", "agent"),
            allowed_tools=("read_file", "agent"),
            max_parallel_subagents=cap,
        )


@pytest.mark.parametrize("cap", [1, 2])
def test_agent_tool_enforces_max_parallel_subagents_and_blocks_until_all_finish(
    monkeypatch, cap
):
    agent = _make_agent(
        tools=("read_file", "agent"),
        allowed_tools=("read_file", "agent"),
        max_parallel_subagents=cap,
    )
    active = 0
    peak = 0
    completed = 0
    lock = threading.Lock()
    if cap == 2:
        both_running = threading.Barrier(2)
    else:
        both_running = None

    def fake_run_subagent(description: str, prompt: str) -> dict:
        nonlocal active, peak, completed
        with lock:
            active += 1
            peak = max(peak, active)
        if both_running is not None and description in ("s1", "s2"):
            both_running.wait(timeout=2)
        else:
            time.sleep(0.02)
        with lock:
            active -= 1
            completed += 1
        return {"ok": True, "result": f"answer:{description}"}

    monkeypatch.setattr(agent, "_run_subagent", fake_run_subagent)
    monkeypatch.setattr(agent, "_log_tool_call", lambda *a, **kw: None)

    calls = [
        _tool_call("a1", "agent", {"description": "s1", "prompt": "q1"}),
        _tool_call("a2", "agent", {"description": "s2", "prompt": "q2"}),
        _tool_call("a3", "agent", {"description": "s3", "prompt": "q3"}),
    ]
    messages: list[dict] = []
    agent._dispatch_tool_calls(calls, messages)

    assert completed == 3
    assert peak == cap
    assert [json.loads(m["content"])["result"] for m in messages] == [
        "answer:s1",
        "answer:s2",
        "answer:s3",
    ]


@pytest.mark.parametrize(
    ("args", "expected_error"),
    [
        ({"description": "  ", "prompt": "valid"}, "description"),
        ({"description": "valid", "prompt": "  "}, "prompt"),
    ],
)
def test_agent_tool_rejects_empty_description_or_prompt(args, expected_error):
    agent = _make_agent(
        tools=("agent",), allowed_tools=("agent",), max_parallel_subagents=1
    )
    result = agent.dispatch_tool("agent", args)
    assert result["ok"] is False
    assert expected_error in result["error"]


def test_reviewer_subagent_is_readonly_prefix_cached_and_blocks_nested_agent(
    isolated_config, monkeypatch
):
    isolated_config.write_text(
        "ai:\n"
        "  models:\n"
        "    fast:\n"
        "      model: anthropic/claude-haiku\n"
        "  code_review:\n"
        "    subagent: fast\n"
    )
    reviewer = _make_reviewer(max_parallel_subagents=2)
    reviewer.shared_user_prompt = "Workspace layout note."

    seen_calls: list[dict] = []
    captured_caps: list[int] = []
    nested_attempt = _tool_call(
        "nested", "agent", {"description": "recurse", "prompt": "nested"}
    )
    bash_call = _tool_call("b1", "bash", {"command": "git log -1"})

    def fake_completion(self, **kwargs):
        seen_calls.append(kwargs)
        if len(seen_calls) == 1:
            return _reply(tool_calls=[nested_attempt, bash_call])
        return _reply(content="### Answer\nVerified.\n\n### Evidence\nfoo.c:10")

    orig_loop = Agent.run_agent_loop

    def spy_loop(self, messages, max_iterations=None, label=None):
        captured_caps.append(max_iterations)
        return orig_loop(self, messages, max_iterations=max_iterations, label=label)

    monkeypatch.setattr(Agent, "completion_with_retry", fake_completion)
    monkeypatch.setattr(Agent, "run_agent_loop", spy_loop)
    monkeypatch.setattr(Agent, "_log_tool_call", lambda *a, **kw: None)

    result = reviewer.dispatch_tool(
        "agent",
        {"description": "check callers", "prompt": "Who calls foo()?"},
    )

    assert result == {
        "ok": True,
        "result": "### Answer\nVerified.\n\n### Evidence\nfoo.c:10",
    }
    assert captured_caps == [25]
    assert len(reviewer.subagents) == 1
    sub = reviewer.subagents[0]
    assert isinstance(sub, Subagent)
    assert sub.model == "anthropic/claude-haiku"
    assert isinstance(sub.docker_manager, ReadOnlyDockerManager)
    # Prefix caching: subagent sends the exact same REVIEW_TOOLS list as Reviewer.
    assert [t["function"]["name"] for t in sub.get_tools()] == [
        TOOLS[k]["function"]["name"] for k in ReviewAgent.REVIEW_TOOLS
    ]
    assert list(sub._allowed_tools) == NAVIGATION_TOOLS + SUBSYSTEM_GUIDE_TOOLS
    # Common system prompt prefix matches Reviewer's header and ctx_block byte-for-byte.
    sys_blocks = seen_calls[0]["messages"][0]["content"]
    assert sys_blocks[0]["text"] == reviewer._system_prompt_header()
    assert sys_blocks[1]["text"] == reviewer.ctx_block
    # Nested agent() was blocked by dispatcher, while bash ran as READONLY_USER.
    tool_msgs = [m for m in seen_calls[1]["messages"] if m.get("role") == "tool"]
    nested_res = json.loads(tool_msgs[0]["content"])
    assert nested_res["ok"] is False
    assert "blocked" in nested_res["error"]
    bash_exec_calls = [
        c
        for c in reviewer.docker_manager.exec_command.call_args_list
        if c.kwargs.get("user") == DockerManager.READONLY_USER
        and "git log -1" in " ".join(c.args[0])
    ]
    assert len(bash_exec_calls) == 1


def test_empty_subagent_response_returns_error_and_warns(isolated_config, monkeypatch):
    reviewer = _make_reviewer(max_parallel_subagents=1)
    monkeypatch.setattr(
        Agent, "completion_with_retry", lambda self, **kw: _reply(content="   ")
    )
    reviewer.logger = Mock()

    result = reviewer.dispatch_tool(
        "agent", {"description": "check", "prompt": "question"}
    )

    assert result["ok"] is False
    assert "empty" in result["error"].lower()
    reviewer.logger.warning.assert_called_once()


@pytest.mark.parametrize("limit", [0, 3])
def test_ai_code_review_setup_gates_agent_tool_on_max_parallel_subagents(
    isolated_config, monkeypatch, limit
):
    isolated_config.write_text(f"ai:\n  max_parallel_subagents: {limit}\n")
    dm = _make_docker_manager()
    commit = SimpleNamespace(
        hexsha="deadbeef",
        summary="subj",
        parents=[SimpleNamespace()],
        stats=SimpleNamespace(files={}),
    )
    review = object.__new__(AiCodeReview)
    review.docker_manager = dm
    review.commit = commit
    review.additional_context = ""
    review.logger = Mock()
    review.repo = Mock()
    review.repo.git.diff.return_value = "diff"
    review.repo.commit.return_value = SimpleNamespace(message="msg")
    monkeypatch.setattr("patchwise.patch_review.ai_agent.agent.TsCache", lambda: Mock())
    monkeypatch.setattr(Agent, "_detect_docs_tree", lambda self: "")

    review.setup()

    assert ("agent" in review.reviewer._allowed_tools) is (limit > 0)
    assert ("agent" in review.reviewer._tools) is True
    assert ("agent" in review.fp_filter._allowed_tools) is False
    assert ("subagent" in review.get_agents()) is (limit > 0)


def test_dashboard_keeps_reviewer_iteration_and_sums_tokens_across_agents():
    console = Console(file=io.StringIO(), width=80, force_terminal=True)
    dash = Dashboard(console)
    dash.on_event(
        events.ITERATION,
        {"label": "exec:t1", "n": 12, "cap": 100, "tokens": 500_000, "budget": 0},
    )
    dash.on_event(events.TOKENS, {"delta": 500_000})
    dash.on_event(
        events.ITERATION,
        {"label": "subagent:1", "n": 2, "cap": 25, "tokens": 10_000, "budget": 0},
    )
    dash.on_event(events.TOKENS, {"delta": 10_000})
    dash.on_event(
        events.TOOL_CALL,
        {
            "label": "subagent:1",
            "iter": 2,
            "name": "agent",
            "args": {"description": "trace irq locking", "prompt": "long prompt"},
            "ok": True,
        },
    )

    assert dash.label == "exec:t1"
    assert dash.iter_n == 12
    assert dash.iter_cap == 100
    assert dash.tokens == 510_000
    rendered = "\n".join(dash._footer_lines(80))
    assert "trace irq locking" in rendered
    assert "0.51M tok" in rendered

    dash.on_event(events.RUN_DONE, {"summary": {"tokens": 750_000}})
    assert dash.tokens == 750_000
    cap = Console(no_color=True, width=100)
    with cap.capture() as c:
        cap.print(dash.summary_panel())
    assert "750,000" in c.get()
