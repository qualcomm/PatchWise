# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause

import io
import queue
import socket
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from docker.errors import DockerException, NotFound

from patchwise import PACKAGE_PATH
from patchwise.docker import (
    _UNSET,
    DockerExecResult,
    DockerManager,
    RepoOwner,
    _can_adopt_repo_owner,
    _docker_client,
    check_docker_available,
)


def _overlay_manager(external_git_dir=None):
    manager = object.__new__(DockerManager)
    manager.client = Mock()
    manager.logger = Mock()
    manager.container_name = "review"
    manager.repo_path = Path("/repo")
    manager._external_git_dir = external_git_dir
    manager._container_lock = threading.Lock()
    manager._container_object = None
    manager._exec_clients = queue.LifoQueue()
    return manager


def _mock_docker_client(*security_options):
    client = Mock()
    client.info.return_value = {"SecurityOptions": list(security_options)}
    return client


@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ((b"stdout", None), ("stdout", "")),
        ((None, b"stderr"), ("", "stderr")),
        ((None, None), ("", "")),
        (None, ("", "")),
    ],
)
def test_exec_decodes_empty_demuxed_streams(output, expected):
    """Docker's SDK represents an empty demuxed stream as None."""
    manager = _overlay_manager()
    exec_client = Mock()
    exec_client.api.exec_create.return_value = {"Id": "exec-id"}
    exec_client.api.exec_start.return_value = output
    exec_client.api.exec_inspect.return_value = {"ExitCode": 0}
    manager._exec_clients.put(exec_client)
    manager._container = Mock(return_value=Mock(id="container-id"))

    exit_code, streams = manager._exec(
        ["echo", "test"],
        "/tmp",
        input=None,
        text=True,
        user=None,
        environment=None,
    )

    assert exit_code == 0
    assert streams == expected


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("/container/path", {"host": {"bind": "/container/path", "mode": "ro"}}),
        ("/container/path:ro", {"host": {"bind": "/container/path", "mode": "ro"}}),
        ("/container/path:rw", {"host": {"bind": "/container/path", "mode": "rw"}}),
    ],
)
def test_mount_preserves_destination_mode(target, expected):
    assert DockerManager._mount("host", target) == expected


@pytest.mark.parametrize("target", ["/input", "/input:ro", "/input:rw"])
def test_start_container_preserves_caller_mount_mode_and_writable_build_volume(
    monkeypatch, target
):
    manager = object.__new__(DockerManager)
    manager._repo_managed = False
    manager._start_container = Mock()
    manager._fix_build_directory_permissions = Mock()
    monkeypatch.setattr(DockerManager, "ts_cache_initialized", True)
    monkeypatch.setattr(DockerManager, "_build_volume", "patchwise-shared-build-4000")

    manager.start_container({"host": target})

    manager._start_container.assert_called_once_with(
        {
            "patchwise-shared-build-4000": {
                "bind": str(manager.build_dir),
                "mode": "rw",
            },
            "host": {
                "bind": "/input",
                "mode": "rw" if target.endswith(":rw") else "ro",
            },
        },
        reset_tree=True,
    )


def test_start_container_initializes_build_volume_only_when_mounted_and_uninitialized(
    monkeypatch,
):
    manager = object.__new__(DockerManager)
    manager._repo_managed = False
    manager._start_container = Mock()
    manager._fix_build_directory_permissions = Mock()
    manager._ensure_ts_cache_service = Mock()
    init_volume = Mock(
        side_effect=lambda: setattr(DockerManager, "_build_volume", "vol") or "vol"
    )
    manager._initialize_shared_build_volume = init_volume
    monkeypatch.setattr(DockerManager, "_build_volume", None)

    manager.start_container(mount_shared_build=False)
    init_volume.assert_not_called()
    assert manager._ensure_ts_cache_service.call_count == 1

    manager.start_container(mount_shared_build=True)
    manager.start_container(mount_shared_build=True)
    init_volume.assert_called_once()
    assert manager._ensure_ts_cache_service.call_count == 3


def test_shared_build_initialization_mount_is_writable_and_name_includes_pid(
    monkeypatch,
):
    manager = _overlay_manager()
    manager.commit_sha = "abcdef012345"
    container = manager.client.containers.run.return_value
    container.exec_run.return_value.exit_code = 0
    monkeypatch.setattr("patchwise.docker.os.getpid", lambda: 123)
    monkeypatch.setattr(DockerManager, "_build_volume", None)
    monkeypatch.setattr(DockerManager, "_adopted_owner", RepoOwner(uid=4000, gid=200))

    volume = manager._initialize_shared_build_volume()

    assert volume == "patchwise-shared-build-4000"
    assert DockerManager._build_volume == "patchwise-shared-build-4000"
    assert manager.client.containers.run.call_args.kwargs["volumes"] == {
        "patchwise-shared-build-4000": {
            "bind": str(DockerManager.build_dir),
            "mode": "rw",
        }
    }
    assert (
        manager.client.containers.run.call_args.kwargs["name"]
        == "patchwise-init-abcdef01-123"
    )
    exec_calls = container.exec_run.call_args_list
    assert len(exec_calls) == 3
    assert exec_calls[0].kwargs["user"] == "root"
    assert exec_calls[0].kwargs["environment"] == {
        "OWNER_UID": "4000",
        "OWNER_GID": "200",
    }
    assert exec_calls[1].args == (
        ["chown", "patchwise:patchwise", str(DockerManager.build_dir)],
    )
    assert exec_calls[1].kwargs["user"] == "root"
    assert exec_calls[2].args == (
        ["mkdir", "-p", str(DockerManager.build_dir / ".ccache")],
    )
    assert exec_calls[2].kwargs["user"] == "patchwise"


def test_shared_build_initialization_uses_default_volume_without_adoption(
    monkeypatch,
):
    manager = _overlay_manager()
    manager.commit_sha = "abcdef012345"
    container = manager.client.containers.run.return_value
    container.exec_run.return_value.exit_code = 0
    monkeypatch.setattr(DockerManager, "_build_volume", None)
    monkeypatch.setattr(DockerManager, "_adopted_owner", None)

    volume = manager._initialize_shared_build_volume()

    assert volume == "patchwise-shared-build"
    assert DockerManager._build_volume == "patchwise-shared-build"
    assert manager.client.containers.run.call_args.kwargs["volumes"] == {
        "patchwise-shared-build": {
            "bind": str(DockerManager.build_dir),
            "mode": "rw",
        }
    }
    assert [
        (entry.args[0], entry.kwargs["user"])
        for entry in container.exec_run.call_args_list
    ] == [
        (["chown", "patchwise:patchwise", str(DockerManager.build_dir)], "root"),
        (["mkdir", "-p", str(DockerManager.build_dir / ".ccache")], "patchwise"),
    ]


def test_init_resolves_adopted_owner_once(monkeypatch, tmp_path):
    client = _mock_docker_client()
    owner_of = Mock(return_value=RepoOwner(uid=4000, gid=200))
    monkeypatch.setattr("patchwise.docker._docker_client", lambda: client)
    monkeypatch.setattr("patchwise.docker.require_workspace_root", lambda _p: None)
    monkeypatch.setattr("patchwise.docker.is_repo_managed", lambda _p: False)
    monkeypatch.setattr(DockerManager, "_find_external_git_dir", lambda _self: None)
    monkeypatch.setattr(RepoOwner, "of", owner_of)
    monkeypatch.setattr(DockerManager, "_adopted_owner", _UNSET)

    first = DockerManager("patchwise-base:latest", "c1", tmp_path, "deadbeef")
    second = DockerManager("patchwise-base:latest", "c2", tmp_path, "deadbeef")

    assert first._adopted_owner == RepoOwner(uid=4000, gid=200)
    assert second._adopted_owner == RepoOwner(uid=4000, gid=200)
    owner_of.assert_called_once_with(tmp_path.resolve())


def test_init_skips_external_git_dir_for_repo_managed_workspace(monkeypatch, tmp_path):
    (tmp_path / ".repo").mkdir()
    monkeypatch.setattr(
        "patchwise.docker._docker_client", lambda: _mock_docker_client()
    )
    monkeypatch.setattr(DockerManager, "_adopted_owner", None)

    manager = DockerManager("patchwise-base:latest", "c1", tmp_path, "deadbeef")

    assert manager._repo_managed is True
    assert manager._external_git_dir is None


def test_exec_demuxes_interleaved_socket_frames_and_writes_stdin():
    manager = _overlay_manager()
    exec_client = Mock()
    container = Mock(id="container-id")
    manager._container = Mock(return_value=container)
    exec_client.api.exec_create.return_value = {"Id": "exec-id"}
    exec_client.api.exec_inspect.return_value = {"ExitCode": 0}
    client_socket, daemon_socket = socket.socketpair()
    exec_client.api.exec_start.return_value = client_socket
    manager._exec_clients.put(exec_client)

    def frame(stream, payload):
        return bytes([stream, 0, 0, 0]) + len(payload).to_bytes(4, "big") + payload

    daemon_socket.sendall(frame(1, b"out-") + frame(2, b"err") + frame(1, b"put"))
    daemon_socket.shutdown(socket.SHUT_WR)

    exit_code, streams = manager._exec(
        ["cat"], "/tmp", input="input", text=True, user=None, environment=None
    )

    assert exit_code == 0
    assert streams == ("out-put", "err")
    assert daemon_socket.recv(5) == b"input"
    daemon_socket.close()


@pytest.mark.parametrize(
    "error",
    [NotFound("missing"), DockerException("unavailable"), OSError("disconnected")],
)
def test_overlay_cleanup_attempts_every_volume_after_error(error):
    manager = _overlay_manager(external_git_dir=Path("/main/.git"))
    manager.client.volumes.get.side_effect = [error, Mock(), Mock()]

    manager._cleanup_overlays()

    assert manager.client.volumes.get.call_args_list == [
        call("patchwise-kernel-review"),
        call("patchwise-gitdir-review"),
        call("patchwise-backing-review"),
    ]


def _overlay_driver_opts(lowerdir, kind):
    return {
        "type": "overlay",
        "o": (
            f"lowerdir={lowerdir},upperdir=/volumes/backing/{kind}/upper,"
            f"workdir=/volumes/backing/{kind}/work,metacopy=on"
        ),
        "device": "overlay",
    }


def test_overlay_setup_only_creates_volumes():
    manager = _overlay_manager()
    manager.client.volumes.get.return_value.attrs = {"Mountpoint": "/volumes/backing"}

    manager._setup_overlays()

    manager.client.volumes.get.return_value.remove.assert_not_called()
    assert manager.client.containers.run.call_args.args[1] == [
        "mkdir",
        "-p",
        "/backing/kernel/upper",
        "/backing/kernel/work",
    ]
    assert manager.client.containers.run.call_args.kwargs["volumes"] == {
        "patchwise-backing-review": {"bind": "/backing", "mode": "rw"}
    }
    assert manager.client.volumes.create.call_args_list == [
        call("patchwise-backing-review"),
        call(
            "patchwise-kernel-review",
            driver="local",
            driver_opts=_overlay_driver_opts("/repo", "kernel"),
        ),
    ]


def test_build_error_includes_image_and_daemon_detail(monkeypatch):
    manager = object.__new__(DockerManager)
    manager.logger = Mock()
    process = Mock(stdout=io.StringIO("daemon unavailable\n"))
    process.wait.return_value = 1
    popen = Mock()
    popen.return_value.__enter__ = Mock(return_value=process)
    popen.return_value.__exit__ = Mock(return_value=False)
    monkeypatch.setattr("patchwise.docker.subprocess.Popen", popen)

    with pytest.raises(
        RuntimeError,
        match="(?s)Failed to build image patchwise-base:latest .*daemon unavailable",
    ):
        manager._build("Dockerfile", "patchwise-base:latest")


def test_build_streams_cli_logs_without_loading_sdk_credentials(monkeypatch):
    manager = object.__new__(DockerManager)
    manager.client = Mock()
    manager.logger = Mock()
    manager.client.api.build.side_effect = DockerException("broken credential helper")
    process = Mock(stdout=io.StringIO("step 1\ndone\n"))
    process.wait.return_value = 0
    popen = Mock()
    popen.return_value.__enter__ = Mock(return_value=process)
    popen.return_value.__exit__ = Mock(return_value=False)
    monkeypatch.setattr("patchwise.docker.subprocess.Popen", popen)

    manager._build("Dockerfile", "patchwise-base:latest")

    popen.assert_called_once_with(
        [
            "docker",
            "build",
            "--rm=true",
            "--force-rm=true",
            "-f",
            "Dockerfile",
            "-t",
            "patchwise-base:latest",
            str(PACKAGE_PATH),
        ],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    manager.logger.debug.assert_has_calls([call("step 1"), call("done")])
    manager.client.api.build.assert_not_called()
    manager.client.images.get.assert_called_once_with("patchwise-base:latest")
    process.wait.assert_called_once()


def test_build_reports_missing_image_after_successful_cli_exit(monkeypatch):
    manager = object.__new__(DockerManager)
    manager.client = Mock()
    manager.logger = Mock()
    manager.client.images.get.side_effect = NotFound("image missing")
    process = Mock(stdout=io.StringIO("done\n"))
    process.wait.return_value = 0
    popen = Mock()
    popen.return_value.__enter__ = Mock(return_value=process)
    popen.return_value.__exit__ = Mock(return_value=False)
    monkeypatch.setattr("patchwise.docker.subprocess.Popen", popen)

    with pytest.raises(RuntimeError, match="Failed to build image test: image missing"):
        manager._build("Dockerfile", "test")


def test_build_reports_missing_cli(monkeypatch):
    manager = object.__new__(DockerManager)
    monkeypatch.setattr(
        "patchwise.docker.subprocess.Popen", Mock(side_effect=FileNotFoundError())
    )

    with pytest.raises(RuntimeError, match="Docker CLI is required.*Install Docker"):
        manager._build("Dockerfile", "patchwise-base:latest")


@pytest.mark.parametrize("output", [(None, b"error"), (b"error", None)])
def test_run_root_handles_empty_demuxed_streams(output):
    manager = object.__new__(DockerManager)
    manager._container = Mock(
        return_value=Mock(
            exec_run=Mock(return_value=SimpleNamespace(exit_code=1, output=output))
        )
    )

    with pytest.raises(RuntimeError, match="error"):
        manager._run_root(["false"])


def test_start_container_cleans_container_and_overlay_after_preparation_failure():
    manager = _overlay_manager()
    manager.image_tag = "image"
    manager.kernel_dir = "/kernel"
    manager._container_object = None
    manager._setup_overlays = Mock()
    manager._container = Mock(return_value=Mock())
    manager._configure_git_identity = Mock()
    manager._prepare_kernel_tree = Mock(side_effect=RuntimeError("git failed"))
    manager._cleanup_overlays = Mock()

    with pytest.raises(RuntimeError, match="git failed"):
        manager._start_container({}, reset_tree=True)

    manager._container.return_value.remove.assert_called_with(force=True)
    assert manager._cleanup_overlays.call_count == 2
    assert manager._container_object is None


def test_ts_cache_restarts_existing_stopped_container(monkeypatch):
    manager = _overlay_manager()
    container = Mock(status="exited")
    manager.client.containers.get.return_value = container
    monkeypatch.setattr(DockerManager, "_wait_ts_cache_ready", Mock())
    monkeypatch.setattr(DockerManager, "ts_cache_initialized", False)

    manager._ensure_ts_cache_service()

    container.reload.assert_called_once()
    container.start.assert_called_once()
    DockerManager._wait_ts_cache_ready.assert_called_once_with(container)
    assert DockerManager.ts_cache_initialized is True


def test_ts_cache_creates_container_when_absent(monkeypatch):
    manager = _overlay_manager()
    manager.client.containers.get.side_effect = NotFound("missing")
    container = Mock()
    manager.client.containers.run.return_value = container
    monkeypatch.setattr("patchwise.docker.redis_address", lambda: ("127.0.0.1", 6380))
    monkeypatch.setattr(DockerManager, "_wait_ts_cache_ready", Mock())
    monkeypatch.setattr(DockerManager, "ts_cache_initialized", False)

    manager._ensure_ts_cache_service()

    assert manager.client.containers.run.call_args.kwargs["ports"] == {
        "6379/tcp": ("127.0.0.1", 6380)
    }
    assert manager.client.containers.run.call_args.kwargs["volumes"] == {
        DockerManager._ts_cache_volume: {"bind": "/data", "mode": "rw"}
    }
    DockerManager._wait_ts_cache_ready.assert_called_once_with(container)
    assert DockerManager.ts_cache_initialized is True


@pytest.mark.parametrize(
    "streams", [("out", "err"), ("", "err"), ("out", ""), ("", "")]
)
def test_run_cmd_with_timer_updates_terminal_until_command_finishes(
    monkeypatch, streams
):
    manager = object.__new__(DockerManager)
    manager.logger = Mock()
    manager.logger.isEnabledFor.return_value = True
    manager.exec_command = Mock(
        return_value=DockerExecResult(0, *(stream.encode() for stream in streams))
    )
    complete = Mock()
    complete.wait.side_effect = [False, True]
    monkeypatch.setattr("patchwise.docker.threading.Event", lambda: complete)
    timer = Mock()

    def make_timer(*, target, daemon):
        timer.start.side_effect = target
        return timer

    monkeypatch.setattr("patchwise.docker.threading.Thread", make_timer)
    monkeypatch.setattr("patchwise.ui.events.has_subscribers", lambda: False)
    writes = []
    monkeypatch.setattr("patchwise.docker.sys.stdout.write", writes.append)
    monkeypatch.setattr("patchwise.docker.sys.stdout.flush", lambda: None)
    monkeypatch.setattr("patchwise.docker.time.monotonic", lambda: 10)

    assert manager.run_cmd_with_timer(["make"], "Building") == "".join(streams)
    assert any("Building... 0s elapsed" in write for write in writes)
    assert writes[-1] == "\r\033[K"
    assert complete.wait.call_args_list == [call(5), call(5)]
    complete.set.assert_called_once()
    timer.join.assert_called_once()
    manager.exec_command.assert_called_once_with(["make"], cwd=None)
    manager.logger.debug.assert_has_calls(
        [call(stream) for stream in streams if stream]
    )


def test_check_docker_available_reports_missing_docker(monkeypatch):
    """A missing Docker socket should direct users to Docker installation help."""
    error = DockerException("Error while fetching server API version")
    error.__cause__ = FileNotFoundError("No such file or directory")
    client = Mock()
    client.ping.side_effect = error
    monkeypatch.setattr("patchwise.docker.docker.from_env", lambda: client)

    with pytest.raises(
        SystemExit, match="Docker is not installed or the Docker socket is unavailable"
    ) as exc:
        check_docker_available()

    assert "https://docs.docker.com/engine/install/" in str(exc.value)


def test_check_docker_available_reports_daemon_error(monkeypatch):
    """Unexpected daemon failures retain their useful SDK error detail."""
    client = Mock()
    client.ping.side_effect = DockerException("daemon is not running")
    monkeypatch.setattr("patchwise.docker.docker.from_env", lambda: client)

    with pytest.raises(SystemExit, match="Unable to reach the Docker daemon") as exc:
        check_docker_available()

    assert "daemon is not running" in str(exc.value)


def test_check_docker_available_reports_permission_error(monkeypatch):
    """Permission failures should tell users how to grant Docker access."""
    client = Mock()
    client.ping.side_effect = DockerException("permission denied while connecting")
    monkeypatch.setattr("patchwise.docker.docker.from_env", lambda: client)

    with pytest.raises(SystemExit, match="Add your user to the 'docker' group"):
        check_docker_available()


def test_docker_client_gives_a_busy_daemon_ten_minutes(monkeypatch):
    from_env = Mock()
    monkeypatch.setattr("patchwise.docker.docker.from_env", from_env)

    assert _docker_client() is from_env.return_value

    from_env.assert_called_once_with(timeout=600)


def test_container_lookup_is_cached():
    manager = _overlay_manager()

    assert manager._container() is manager._container()

    manager.client.containers.get.assert_called_once_with("review")


@pytest.mark.parametrize(
    "error",
    [None, NotFound("missing"), DockerException("busy"), OSError("disconnected")],
)
def test_container_cleanup_invalidates_cached_object(error):
    manager = _overlay_manager()
    container = Mock()
    container.remove.side_effect = error
    manager._container_object = container

    manager._cleanup_container()

    container.remove.assert_called_once_with(force=True)
    assert manager._container_object is None
    assert manager._container() is manager.client.containers.get.return_value


def test_start_container_removes_stale_resources_before_setup_and_caches_new_container():
    manager = _overlay_manager()
    manager.image_tag = "image"
    manager._container_object = None
    manager._configure_git_identity = Mock()
    manager._prepare_kernel_tree = Mock()
    calls = Mock()
    calls.attach_mock(manager.client.containers.get, "get_container")
    calls.attach_mock(manager.client.volumes.get, "get_volume")
    manager._setup_overlays = Mock()
    calls.attach_mock(manager._setup_overlays, "setup")
    calls.attach_mock(manager.client.containers.run, "run")

    manager._start_container({}, reset_tree=True)

    assert calls.mock_calls[:6] == [
        call.get_container("review"),
        call.get_container().remove(force=True),
        call.get_volume("patchwise-kernel-review"),
        call.get_volume().remove(force=True),
        call.get_volume("patchwise-backing-review"),
        call.get_volume().remove(force=True),
    ]
    assert calls.mock_calls[6] == call.setup()
    assert manager.client.containers.run.call_args.kwargs["volumes"] == {
        "patchwise-kernel-review": {"bind": str(manager.kernel_dir), "mode": "rw"}
    }
    assert manager._container() is manager.client.containers.run.return_value
    manager.client.containers.get.assert_called_once_with("review")


@pytest.mark.parametrize("stage", ["backing", "helper", "overlay"])
def test_start_container_cleans_partial_overlay_after_setup_failure(stage):
    manager = _overlay_manager()
    manager._container_object = None
    manager.client.containers.get.side_effect = NotFound("missing")
    manager.client.volumes.get.return_value.attrs = {"Mountpoint": "/backing"}
    error = DockerException("setup failed")
    if stage == "helper":
        manager.client.containers.run.side_effect = error
    else:
        manager.client.volumes.create.side_effect = (
            error if stage == "backing" else [Mock(), error]
        )

    with pytest.raises(
        RuntimeError, match="Failed to start container review: setup failed"
    ):
        manager._start_container({}, reset_tree=True)

    assert manager.client.volumes.get.call_args_list[-2:] == [
        call("patchwise-kernel-review"),
        call("patchwise-backing-review"),
    ]
    assert manager._container_object is None


@pytest.mark.parametrize(
    "error", [DockerException("unavailable"), OSError("disconnected")]
)
def test_start_container_preserves_preparation_error_when_cleanup_fails(error):
    manager = _overlay_manager()
    manager.image_tag = "image"
    manager._container_object = None
    manager.client.containers.get.side_effect = NotFound("missing")
    manager._setup_overlays = Mock()
    manager._configure_git_identity = Mock(side_effect=RuntimeError("git failed"))
    manager.client.containers.run.return_value.remove.side_effect = error
    manager.client.volumes.get.return_value.remove.side_effect = error

    with pytest.raises(RuntimeError, match="git failed"):
        manager._start_container({}, reset_tree=True)

    assert manager._container_object is None


def test_start_container_cleans_resources_after_permission_failure(monkeypatch):
    manager = object.__new__(DockerManager)
    manager._repo_managed = False
    manager._start_container = Mock()
    manager._fix_build_directory_permissions = Mock(
        side_effect=RuntimeError("chown failed")
    )
    manager._cleanup_container = Mock()
    manager._cleanup_overlays = Mock()
    monkeypatch.setattr(DockerManager, "ts_cache_initialized", True)
    monkeypatch.setattr(DockerManager, "_build_volume", "patchwise-shared-build-4000")

    with pytest.raises(RuntimeError, match="chown failed"):
        manager.start_container()

    manager._cleanup_container.assert_called_once()
    manager._cleanup_overlays.assert_called_once()


def test_stop_container_invalidates_cached_object():
    manager = _overlay_manager()
    container = Mock()
    manager._container_object = container

    manager.stop_container()

    container.stop.assert_called_once()
    container.remove.assert_called_once()
    assert manager._container_object is None


def test_repo_owner_is_adopted_on_plain_docker():
    owner = RepoOwner(uid=4000, gid=200)

    assert _can_adopt_repo_owner(
        _mock_docker_client("name=seccomp,profile=builtin"), owner
    )


@pytest.mark.parametrize(("uid", "gid"), [(0, 200), (4000, 0)])
def test_root_ids_are_never_adopted(uid, gid):
    owner = RepoOwner(uid=uid, gid=gid)

    assert not _can_adopt_repo_owner(_mock_docker_client(), owner)


@pytest.mark.parametrize("option", ["name=rootless", "name=userns"])
def test_repo_owner_is_not_adopted_on_remapped_docker(option):
    owner = RepoOwner(uid=4000, gid=200)

    assert not _can_adopt_repo_owner(_mock_docker_client(option), owner)


def _prepare_manager(*, adopted_owner, external_git_dir=None):
    manager = _overlay_manager(external_git_dir=external_git_dir)
    manager.commit_sha = "deadbeef"
    manager.git_subdir = ""
    manager._adopted_owner = adopted_owner
    container = Mock()
    container.exec_run.return_value.exit_code = 0
    manager._container = Mock(return_value=container)
    return manager, container


def test_prepare_kernel_tree_adopts_owner_and_resets_as_patchwise():
    manager, container = _prepare_manager(
        adopted_owner=RepoOwner(uid=4000, gid=200),
        external_git_dir=Path("/main/.git"),
    )

    manager._prepare_kernel_tree(reset_tree=True)

    exec_calls = container.exec_run.call_args_list
    assert len(exec_calls) == 5
    assert exec_calls[0].args == (
        ["git", "config", "--system", "--add", "safe.directory", "*"],
    )
    assert exec_calls[0].kwargs["user"] == "root"
    assert exec_calls[1].kwargs["user"] == "root"
    assert exec_calls[1].kwargs["environment"] == {
        "OWNER_UID": "4000",
        "OWNER_GID": "200",
    }
    assert exec_calls[2].args == (
        ["chown", "patchwise:patchwise", str(manager.kernel_dir), "/main/.git"],
    )
    assert exec_calls[2].kwargs["user"] == "root"
    assert exec_calls[3].args == (["git", "reset", "--hard", "deadbeef"],)
    assert exec_calls[3].kwargs["user"] == "patchwise"
    assert exec_calls[3].kwargs["workdir"] == str(manager.kernel_dir)
    assert exec_calls[4].args == (["git", "clean", "-fdx"],)
    assert exec_calls[4].kwargs["user"] == "patchwise"
    assert exec_calls[4].kwargs["workdir"] == str(manager.kernel_dir)


def test_prepare_kernel_tree_adopts_owner_without_reset_when_reset_disabled():
    manager, container = _prepare_manager(adopted_owner=RepoOwner(uid=4000, gid=200))

    manager._prepare_kernel_tree(reset_tree=False)

    exec_calls = container.exec_run.call_args_list
    assert len(exec_calls) == 3
    assert exec_calls[1].kwargs["environment"] == {
        "OWNER_UID": "4000",
        "OWNER_GID": "200",
    }
    assert exec_calls[2].args == (
        ["chown", "patchwise:patchwise", str(manager.kernel_dir)],
    )


def test_prepare_kernel_tree_falls_back_to_root_reset_and_chown_when_unadopted():
    manager, container = _prepare_manager(
        adopted_owner=None,
        external_git_dir=Path("/main/.git"),
    )

    manager._prepare_kernel_tree(reset_tree=True)

    assert [
        (entry.args[0], entry.kwargs["user"])
        for entry in container.exec_run.call_args_list
    ] == [
        (["git", "config", "--system", "--add", "safe.directory", "*"], "root"),
        (["git", "reset", "--hard", "deadbeef"], "root"),
        (["git", "clean", "-fdx"], "root"),
        (
            [
                "chown",
                "-R",
                "patchwise:patchwise",
                str(manager.kernel_dir),
                "/main/.git",
            ],
            "root",
        ),
    ]


def test_prepare_kernel_tree_skips_adoption_and_reset_when_unadopted_and_reset_disabled():
    manager, container = _prepare_manager(adopted_owner=None)

    manager._prepare_kernel_tree(reset_tree=False)

    assert [
        (entry.args[0], entry.kwargs["user"])
        for entry in container.exec_run.call_args_list
    ] == [
        (["git", "config", "--system", "--add", "safe.directory", "*"], "root"),
    ]
