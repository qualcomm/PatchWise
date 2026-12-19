# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause

from concurrent.futures import (
    Future,
    ThreadPoolExecutor,
    TimeoutError as FutureTimeoutError,
)
from dataclasses import FrozenInstanceError
import queue
import socket
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from docker.errors import DockerException

from patchwise.docker import DockerExecResult, DockerManager


@pytest.mark.parametrize("field", ["stdout", "stderr"])
def test_exec_result_decodes_unicode_without_changing_bytes(field):
    text = "中文 日本語 العربية"
    raw = text.encode("utf-8")
    result = DockerExecResult(7, raw, raw)

    assert getattr(result, f"{field}_text")() == text
    assert getattr(result, field) == raw
    assert result.exit_code == 7
    with pytest.raises(FrozenInstanceError):
        result.exit_code = 0


@pytest.mark.parametrize("field", ["stdout", "stderr"])
def test_exec_result_encoding_and_error_overrides(field):
    raw = "日本語".encode("shift_jis")
    result = DockerExecResult(0, raw, raw)
    decode = getattr(result, f"{field}_text")

    assert decode(encoding="shift_jis") == "日本語"
    assert decode() == raw.decode("utf-8", errors="replace")
    assert decode(errors="ignore") == raw.decode("utf-8", errors="ignore")
    with pytest.raises(UnicodeDecodeError):
        decode(errors="strict")
    with pytest.raises(LookupError):
        decode(encoding="not-an-encoding")
    assert getattr(result, field) == raw


def test_exec_result_empty_streams():
    result = DockerExecResult(0, b"", b"")
    assert result.stdout_text() == result.stderr_text() == ""


@pytest.fixture
def manager():
    manager = object.__new__(DockerManager)
    manager.logger = Mock()
    manager._container_lock = threading.Lock()
    manager._container_object = None
    manager._exec_clients = queue.LifoQueue()
    return manager


@pytest.mark.parametrize(
    "output", [(b"out\xff", None), (None, b"err\xff"), (None, None), None]
)
def test_exec_command_keeps_sdk_bytes_and_normalizes_empty_streams(manager, output):
    exec_client = Mock()
    exec_client.api.exec_create.return_value = {"Id": "exec-id"}
    exec_client.api.exec_start.return_value = output
    exec_client.api.exec_inspect.return_value = {"ExitCode": 9}
    manager._exec_clients.put(exec_client)
    manager._container = Mock(return_value=Mock(id="container-id"))

    result = manager.exec_command(["test"], user="root", environment={"LANG": "C"})

    stdout, stderr = output or (None, None)
    assert result == DockerExecResult(9, stdout or b"", stderr or b"")
    exec_client.api.exec_create.assert_called_once_with(
        "container-id",
        ["test"],
        stdin=False,
        stdout=True,
        stderr=True,
        workdir=str(manager.sandbox_path),
        user="root",
        environment={"LANG": "C"},
    )
    exec_client.api.exec_start.assert_called_once_with("exec-id", demux=True)


@pytest.mark.parametrize("input", ["中文", b"\x00\xff", "", b""])
def test_exec_command_supplies_buffered_input_and_keeps_binary_output(manager, input):
    exec_client = Mock()
    manager._container = Mock(return_value=Mock(id="container-id"))
    exec_client.api.exec_create.return_value = {"Id": "exec-id"}
    exec_client.api.exec_inspect.return_value = {"ExitCode": 3}
    client_socket, daemon_socket = socket.socketpair()
    exec_client.api.exec_start.return_value = client_socket
    manager._exec_clients.put(exec_client)
    payload = input.encode("utf-8") if isinstance(input, str) else input
    raw = b"\x00\xff"
    daemon_socket.sendall(bytes([1, 0, 0, 0]) + len(raw).to_bytes(4, "big") + raw)
    daemon_socket.shutdown(socket.SHUT_WR)
    try:
        result = manager.exec_command(["cat"], cwd="/tmp", input=input)
        assert result == DockerExecResult(3, raw, b"")
        assert daemon_socket.recv(1024) == payload
        assert daemon_socket.recv(1) == b""
        assert client_socket.fileno() == -1
        exec_client.api.exec_create.assert_called_once_with(
            "container-id",
            ["cat"],
            stdin=True,
            stdout=True,
            stderr=True,
            workdir="/tmp",
            user=None,
            environment=None,
        )
    finally:
        daemon_socket.close()
        client_socket.close()


@pytest.mark.parametrize("wait_timeout", [None, 1])
@pytest.mark.parametrize(
    "error", [DockerException("disconnected"), TimeoutError("transport")]
)
def test_exec_command_preserves_execution_failures(manager, wait_timeout, error):
    manager._exec = Mock(side_effect=error)
    with pytest.raises(type(error)) as exc:
        manager.exec_command(["true"], wait_timeout=wait_timeout)
    assert exc.value is error


@pytest.mark.parametrize("repetitions", [1, 3])
def test_exec_command_wait_timeout_does_not_cancel_or_retry(manager, repetitions):
    release = threading.Event()
    started = [threading.Event() for _ in range(repetitions)]
    finished = [threading.Event() for _ in range(repetitions)]

    def execute(command, *_args, **_kwargs):
        index = int(command[1])
        started[index].set()
        try:
            release.wait()
            return 0, (b"done", b"")
        finally:
            finished[index].set()

    manager._exec = Mock(side_effect=execute)
    try:
        for index in range(repetitions):
            with pytest.raises(TimeoutError, match="command was not cancelled"):
                manager.exec_command(["command", str(index)], wait_timeout=0.01)
            assert started[index].wait(1)
            # The original worker remains alive; there is no cancellation or
            # second execution to retry or collect a fabricated result.
            assert not finished[index].is_set()
        assert manager._exec.call_count == repetitions
    finally:
        release.set()
        for event in finished:
            assert event.wait(1)


def test_exec_command_returns_result_with_bounded_wait(manager):
    manager._exec = Mock(return_value=(0, (b"done", b"")))
    assert manager.exec_command(["true"], wait_timeout=1) == DockerExecResult(
        0, b"done", b""
    )


@pytest.mark.parametrize(
    "error", [None, DockerException("disconnected"), TimeoutError("transport")]
)
def test_exec_command_preserves_completion_at_wait_boundary(
    manager, monkeypatch, error
):
    thread = Mock()

    class BoundaryFuture(Future):
        def result(self, timeout=None):
            if timeout is not None:
                # Complete after the timed wait expires but before the caller
                # checks done(), without relying on thread scheduling or sleeps.
                thread.call_args.kwargs["target"]()
                raise FutureTimeoutError()
            return super().result()

    future = BoundaryFuture()
    monkeypatch.setattr("patchwise.docker.Future", lambda: future)
    monkeypatch.setattr("patchwise.docker.threading.Thread", thread)
    manager._exec = Mock(return_value=(7, (b"out", b"err")), side_effect=error)

    if error is None:
        assert manager.exec_command(["test"], wait_timeout=1) == DockerExecResult(
            7, b"out", b"err"
        )
    else:
        with pytest.raises(type(error)) as exc:
            manager.exec_command(["test"], wait_timeout=1)
        assert exc.value is error
    assert future.done()
    manager._exec.assert_called_once()
    thread.assert_called_once()
    assert thread.call_args.kwargs["daemon"] is True
    thread.return_value.start.assert_called_once_with()


def test_exec_command_reports_expiration_before_worker_completes(manager, monkeypatch):
    class ExpiredFuture(Future):
        def result(self, timeout=None):
            if timeout is not None:
                raise FutureTimeoutError()
            return super().result()

    future = ExpiredFuture()
    thread = Mock()
    monkeypatch.setattr("patchwise.docker.Future", lambda: future)
    monkeypatch.setattr("patchwise.docker.threading.Thread", thread)
    manager._exec = Mock(return_value=(0, (b"done", b"")))

    with pytest.raises(TimeoutError, match="no complete output or exit code"):
        manager.exec_command(["test"], wait_timeout=1)
    assert not future.done()
    assert not future.cancelled()
    manager._exec.assert_not_called()
    thread.assert_called_once()
    thread.return_value.start.assert_called_once_with()

    # The original worker can still finish; expiration did not cancel or retry it.
    thread.call_args.kwargs["target"]()
    assert future.result() == DockerExecResult(0, b"done", b"")
    manager._exec.assert_called_once()


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan")])
def test_exec_command_rejects_invalid_wait_timeout(manager, timeout):
    manager._exec = Mock()
    with pytest.raises(ValueError, match="finite and positive"):
        manager.exec_command(["true"], wait_timeout=timeout)
    manager._exec.assert_not_called()


def test_exec_command_rejects_non_buffered_input(manager):
    manager._exec = Mock()
    with pytest.raises(TypeError, match="str or bytes"):
        manager.exec_command(["cat"], input=object())
    manager._exec.assert_not_called()


@pytest.mark.parametrize("subscribers,info", [(True, True), (False, False)])
def test_timer_does_not_write_when_dashboard_or_log_level_suppresses_it(
    manager, monkeypatch, subscribers, info
):
    manager.logger.isEnabledFor.return_value = info
    manager.exec_command = Mock(return_value=DockerExecResult(0, b"", b"diagnostic"))
    monkeypatch.setattr("patchwise.ui.events.has_subscribers", lambda: subscribers)
    write = Mock()
    thread = Mock()
    monkeypatch.setattr("patchwise.docker.sys.stdout.write", write)
    monkeypatch.setattr("patchwise.docker.threading.Thread", thread)

    assert manager.run_cmd_with_timer(["make"], "Building") == "diagnostic"
    write.assert_not_called()
    thread.assert_not_called()
    manager.logger.debug.assert_any_call("diagnostic")


def test_timer_is_stopped_and_terminal_cleared_on_execution_error(manager, monkeypatch):
    manager.logger.isEnabledFor.return_value = True
    manager.exec_command = Mock(side_effect=DockerException("disconnected"))
    monkeypatch.setattr("patchwise.ui.events.has_subscribers", lambda: False)
    complete = Mock()
    timer = Mock()
    write = Mock()
    monkeypatch.setattr("patchwise.docker.threading.Event", lambda: complete)
    monkeypatch.setattr("patchwise.docker.threading.Thread", Mock(return_value=timer))
    monkeypatch.setattr("patchwise.docker.sys.stdout.write", write)
    monkeypatch.setattr("patchwise.docker.sys.stdout.flush", Mock())

    with pytest.raises(DockerException, match="disconnected"):
        manager.run_cmd_with_timer(["make"], "Building")
    complete.set.assert_called_once()
    timer.join.assert_called_once()
    write.assert_called_once_with("\r\033[K")


@pytest.mark.parametrize("exit_code", [0, 1])
def test_file_helpers_use_execution_result(manager, exit_code):
    manager.exec_command = Mock(
        return_value=DockerExecResult(exit_code, b"content", b"error")
    )
    assert manager.read_file("/tmp/file") == ("content" if exit_code == 0 else False)
    manager.exec_command.assert_called_once_with(["cat", "/tmp/file"], user=None)
    manager.exec_command.reset_mock()
    assert manager.write_file("/tmp/file", "中文") is (exit_code == 0)
    manager.exec_command.assert_called_once_with(
        ["tee", "/tmp/file"], input="中文", user=None
    )


def test_parallel_execs_borrow_separate_pooled_clients(manager, monkeypatch):
    barrier = threading.Barrier(2)
    created_clients = []

    def make_client():
        client = Mock()
        client.api.exec_create.return_value = {"Id": f"exec-{len(created_clients)}"}

        def start(_exec_id, demux=True):
            del demux
            barrier.wait(timeout=2)
            return b"ok", b""

        client.api.exec_start.side_effect = start
        client.api.exec_inspect.return_value = {"ExitCode": 0}
        created_clients.append(client)
        return client

    monkeypatch.setattr("patchwise.docker._docker_client", make_client)
    manager._container = Mock(return_value=Mock(id="container-id"))

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(lambda i: manager.exec_command(["echo", str(i)]), [1, 2])
        )

    assert len(created_clients) == 2
    assert all(r == DockerExecResult(0, b"ok", b"") for r in results)
    assert manager._exec_clients.qsize() == 2


def test_failed_exec_closes_client_instead_of_returning_it_to_pool(manager):
    broken = Mock()
    broken.api.exec_create.return_value = {"Id": "exec-id"}
    broken.api.exec_start.side_effect = DockerException("broken")
    manager._exec_clients.put(broken)
    manager._container = Mock(return_value=Mock(id="container-id"))

    with pytest.raises(DockerException, match="broken"):
        manager.exec_command(["echo", "fail"])

    broken.close.assert_called_once()
    assert manager._exec_clients.empty()


def test_readonly_view_forces_readonly_user_for_all_operations(manager):
    manager.exec_command = Mock(return_value=DockerExecResult(0, b"content", b""))
    readonly = manager.as_readonly()

    readonly.exec_command(["git", "log"], cwd="/repo", user="root")
    manager.exec_command.assert_called_once_with(
        ["git", "log"],
        cwd="/repo",
        input=None,
        user=DockerManager.READONLY_USER,
        environment=None,
        wait_timeout=None,
    )
    manager.exec_command.reset_mock()

    assert readonly.read_file("/repo/a.c") == "content"
    manager.exec_command.assert_called_once_with(
        ["cat", "/repo/a.c"], user=DockerManager.READONLY_USER
    )
    manager.exec_command.reset_mock()

    assert readonly.write_file("/repo/a.c", "x") is True
    manager.exec_command.assert_called_once_with(
        ["tee", "/repo/a.c"], input="x", user=DockerManager.READONLY_USER
    )
