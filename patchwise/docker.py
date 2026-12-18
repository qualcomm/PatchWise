# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause

"""Docker lifecycle management backed by the official Python Docker SDK."""

import logging
import math
import os
import socket
import subprocess
import sys
import threading
import time
from collections import deque
from concurrent.futures import Future, TimeoutError as FutureTimeoutError
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Optional, Union

import docker
import requests
from docker.errors import DockerException, NotFound
from docker.models.containers import Container
from docker.utils.socket import STDERR, STDOUT, frames_iter
from git import Repo

from patchwise import PACKAGE_NAME, PACKAGE_PATH
from patchwise.utils.config import parse_config, redis_address
from patchwise.utils.repo_workspace import is_repo_managed, require_workspace_root

_GIT_COMMITTER = parse_config()["git_committer"]

# A review cannot go on without the daemon's answer, so give a busy daemon
# time. The SDK's 60s default gave up on requests that dockerd still carried
# out, such as creating a container that then leaked holding its volumes.
_DOCKER_TIMEOUT = 600
# The SDK lets a request timeout through as is, not as a DockerException.
_DOCKER_ERRORS = (DockerException, requests.exceptions.Timeout)


def _error_text(error: BaseException) -> str:
    """Return the useful daemon error text from an SDK exception."""
    if isinstance(error, requests.exceptions.Timeout):
        return f"the Docker daemon did not answer within {_DOCKER_TIMEOUT}s"
    return str(getattr(error, "explanation", None) or error).strip()


def _has_cause(error: BaseException, exception_type: type[BaseException]) -> bool:
    """Return whether an exception or one of its causes has the given type."""
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        if isinstance(error, exception_type):
            return True
        seen.add(id(error))
        error = error.__cause__ or error.__context__
    return False


class DockerError(RuntimeError):
    """A Docker operation failed, so patchwise cannot go on."""


def _docker_error(action: str, error: Exception) -> DockerError:
    """Add operation context while preserving the Docker daemon's detail."""
    return DockerError(f"Failed to {action}: {_error_text(error)}")


def check_docker_available() -> None:
    """Fail fast with a clear message if the Docker daemon cannot be used."""
    try:
        docker.from_env().ping()
    except DockerException as error:
        detail = _error_text(error)
        if _has_cause(error, FileNotFoundError):
            sys.exit(
                "Docker is not installed or the Docker socket is unavailable. "
                "Install and start Docker: "
                f"https://docs.docker.com/engine/install/\n{detail}"
            )
        if "permission denied" in detail.lower():
            sys.exit(
                "Permission denied when talking to the Docker daemon. "
                "Add your user to the 'docker' group (sudo usermod -aG docker "
                "$USER, then log out/in) or run patchwise with sufficient "
                f"privileges.\n{detail}"
            )
        sys.exit(
            "Unable to reach the Docker daemon. Ensure Docker is installed and "
            f"running:\n{detail}"
        )


def _docker_client() -> docker.DockerClient:
    return docker.from_env(timeout=_DOCKER_TIMEOUT)


@dataclass(frozen=True)
class DockerExecResult:
    """Buffered SDK output, kept as bytes so decoding never loses the originals."""

    exit_code: int
    stdout: bytes
    stderr: bytes

    def stdout_text(self, encoding: str = "utf-8", errors: str = "replace") -> str:
        return self.stdout.decode(encoding, errors=errors)

    def stderr_text(self, encoding: str = "utf-8", errors: str = "replace") -> str:
        return self.stderr.decode(encoding, errors=errors)


class DockerManager:
    build_volume_initialized = False
    _build_volume_name = "patchwise-shared-build"
    sandbox_path = Path("/home") / PACKAGE_NAME
    build_dir = sandbox_path / "build"
    kernel_dir = sandbox_path / "kernel"
    # Nothing we run in a container needs network (packages are installed at image
    # build time), and the agent runs model-composed shell commands over an
    # untrusted patch, so denying egress keeps a prompt injection sandboxed.
    _network_mode = "none"

    ts_cache_initialized = False
    _ts_cache_container = "patchwise-ts-cache"
    _ts_cache_volume = "patchwise-ts-cache"
    _ts_cache_container_port = 6379

    def __init__(
        self,
        image_tag: str,
        container_name: str,
        repo_path: Path,
        commit_sha: str,
        git_subdir: str = "",
    ):
        self.logger = logging.getLogger(
            f"{PACKAGE_NAME}.{self.__class__.__name__.lower()}"
        )
        self.image_tag = image_tag
        self.container_name = container_name
        self.repo_path = repo_path.resolve()
        self.commit_sha = commit_sha
        self.git_subdir = (git_subdir or "").strip("/")
        self._container_object: Optional[Container] = None
        self.client = _docker_client()
        require_workspace_root(str(self.repo_path))
        self._repo_managed = is_repo_managed(str(self.repo_path))
        self._external_git_dir = self._find_external_git_dir()

    def _find_external_git_dir(self) -> Optional[Path]:
        """Return the git common dir when it lives outside ``repo_path``.

        A ``git worktree`` checkout's ``.git`` is a file pointing at an
        absolute path in the main clone; only ``repo_path`` is mounted, so
        that directory must be mounted separately at the same path.
        """
        git_tree = self.repo_path / self.git_subdir
        common_dir = Path(Repo(git_tree).common_dir).resolve()
        return None if common_dir.is_relative_to(self.repo_path) else common_dir

    @property
    def _git_workdir(self) -> str:
        return "/".join(filter(None, [str(self.kernel_dir), self.git_subdir]))

    @property
    def _backing_volume_name(self) -> str:
        return f"patchwise-backing-{self.container_name}"

    def _overlay_volume_name(self, kind: str) -> str:
        return f"patchwise-{kind}-{self.container_name}"

    @property
    def _overlays(self) -> list[tuple[str, Path, str]]:
        """Return ``(kind, host lowerdir, container target)`` per overlay."""
        overlays = [("kernel", self.repo_path, str(self.kernel_dir))]
        if self._external_git_dir:
            git_dir = self._external_git_dir
            overlays.append(("gitdir", git_dir, str(git_dir)))
        return overlays

    @staticmethod
    def _mount(source: str, target: str) -> dict[str, dict[str, str]]:
        destination, _, mode = target.partition(":")
        return {source: {"bind": destination, "mode": mode or "ro"}}

    def _setup_overlays(self) -> None:
        """Create overlay volumes backed by one Docker-managed volume.

        The overlay upper and work directories must not depend on the host
        sandbox path, which can be a small tmpfs. Keeping them in a Docker
        volume places the writable overlay data in Docker's persistent storage.
        Each overlay gets its own ``<kind>/upper`` and ``<kind>/work`` there.
        """
        backing_volume = self._backing_volume_name
        overlays = self._overlays
        self.logger.debug("Creating overlay backing volume '%s'...", backing_volume)
        self.client.volumes.create(backing_volume)
        self.client.containers.run(
            "patchwise-base:latest",
            [
                "mkdir",
                "-p",
                *(
                    f"/backing/{kind}/{d}"
                    for kind, _, _ in overlays
                    for d in ("upper", "work")
                ),
            ],
            remove=True,
            user="root",
            network_mode=self._network_mode,
            volumes=self._mount(backing_volume, "/backing:rw"),
        )
        mountpoint = self.client.volumes.get(backing_volume).attrs["Mountpoint"]
        for kind, lowerdir, _ in overlays:
            volume_name = self._overlay_volume_name(kind)
            self.client.volumes.create(
                volume_name,
                driver="local",
                driver_opts={
                    "type": "overlay",
                    "o": (
                        f"lowerdir={lowerdir},upperdir={mountpoint}/{kind}/upper,"
                        f"workdir={mountpoint}/{kind}/work,metacopy=on"
                    ),
                    "device": "overlay",
                },
            )
            self.logger.debug("Overlay volume '%s' created.", volume_name)

    def _cleanup_overlays(self) -> None:
        # Remove the overlays before the volume holding their upper/work dirs.
        volumes = [self._overlay_volume_name(kind) for kind, _, _ in self._overlays]
        for volume in (*volumes, self._backing_volume_name):
            try:
                self.client.volumes.get(volume).remove(force=True)
            except NotFound:
                continue
            except Exception as error:
                self.logger.warning(
                    "Failed to remove overlay volume %s: %s", volume, _error_text(error)
                )
        self.logger.debug("Overlays for %s cleaned up.", self.container_name)

    def _build(self, dockerfile: Path, tag: str) -> None:
        """Keep CLI builds for BuildKit and registry-specific credential lookup.

        The SDK's legacy build API loads every configured credential helper,
        so a broken helper for an unrelated registry can prevent all builds.
        Drain output into the file log rather than corrupting the dashboard.
        """
        command = [
            "docker",
            "build",
            "--rm=true",
            "--force-rm=true",
            "-f",
            str(dockerfile),
            "-t",
            tag,
            str(PACKAGE_PATH),
        ]
        output: deque[str] = deque(maxlen=20)
        try:
            with subprocess.Popen(
                command,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            ) as process:
                if process.stdout:
                    for line in process.stdout:
                        self.logger.debug(line.rstrip())
                        output.append(line)
                code = process.wait()
                if code:
                    raise RuntimeError(
                        f"Failed to build image {tag} (exit code {code}):\n"
                        + "".join(output).strip()
                    )
            self.client.images.get(tag)
        except _DOCKER_ERRORS as error:
            raise _docker_error(f"build image {tag}", error) from error
        except FileNotFoundError as error:
            raise RuntimeError(
                "Docker CLI is required to build images. Install Docker: "
                "https://docs.docker.com/engine/install/"
            ) from error
        except OSError as error:
            raise RuntimeError(f"Failed to build image {tag}: {error}") from error

    def build_image(self, dockerfile_path: Path) -> None:
        base_image_tag = "patchwise-base:latest"
        self.logger.info("Building base Docker image %s...", base_image_tag)
        self._build(PACKAGE_PATH / "dockerfiles" / "base.Dockerfile", base_image_tag)
        self.logger.info("Base Docker image %s built successfully.", base_image_tag)
        if self.image_tag != base_image_tag:
            self.logger.info("Building tool-specific image %s...", self.image_tag)
            self._build(dockerfile_path, self.image_tag)
            self.logger.info(
                "Tool-specific image %s built successfully.", self.image_tag
            )

    def _container(self) -> Container:
        if self._container_object is None:
            self._container_object = self.client.containers.get(self.container_name)
        return self._container_object

    def _cleanup_container(self) -> None:
        try:
            self._container().remove(force=True)
        except NotFound:
            pass
        except Exception as error:
            self.logger.warning(
                "Failed to remove container %s: %s",
                self.container_name,
                _error_text(error),
            )
        finally:
            self._container_object = None

    def _start_container(
        self, mounts: dict[str, dict[str, str]], *, reset_tree: bool
    ) -> None:
        try:
            self._cleanup_container()
            self._cleanup_overlays()
            self._setup_overlays()
            for kind, _, target in self._overlays:
                mounts.update(
                    self._mount(self._overlay_volume_name(kind), f"{target}:rw")
                )
            self.logger.info("Starting container %s...", self.container_name)
            self._container_object = self.client.containers.run(
                self.image_tag,
                ["tail", "-f", "/dev/null"],
                detach=True,
                name=self.container_name,
                network_mode=self._network_mode,
                volumes=mounts,
            )
            self._configure_git_identity()
            self._prepare_kernel_tree(reset_tree=reset_tree)
            self.logger.info("Container %s started successfully.", self.container_name)
        except Exception as error:
            # Preparation may fail after the container has started. Remove it
            # before releasing its overlay volumes, otherwise Docker keeps the
            # volumes in use and teardown leaks both resources.
            self._cleanup_container()
            self._cleanup_overlays()
            if isinstance(error, _DOCKER_ERRORS):
                raise _docker_error(
                    f"start container {self.container_name}", error
                ) from error
            raise

    def start_container(
        self,
        mounts: Optional[dict[Path, str]] = None,
        *,
        mount_shared_build: bool = True,
        reset_tree: bool = True,
    ) -> None:
        docker_mounts: dict[str, dict[str, str]] = {}
        if mount_shared_build:
            docker_mounts.update(
                self._mount(self._build_volume_name, f"{self.build_dir}:rw")
            )
        for host, destination in (mounts or {}).items():
            docker_mounts.update(self._mount(str(host), destination))
        # Users are responsible for preparing repo-managed trees for review;
        # resetting them would discard their workspace state.
        self._start_container(
            docker_mounts,
            reset_tree=False if self._repo_managed else reset_tree,
        )
        if mount_shared_build:
            try:
                self._fix_build_directory_permissions()
            except Exception:
                self._cleanup_container()
                self._cleanup_overlays()
                raise

    def _exec(
        self,
        command: list[str],
        cwd: str,
        *,
        input: Any,
        text: bool,
        user: Optional[str],
        environment: Optional[dict[str, str]],
    ) -> tuple[int, tuple[Any, Any]]:
        container = self._container()
        if input is None:
            result = container.exec_run(
                command, workdir=cwd, user=user, environment=environment, demux=True
            )
            stdout, stderr = result.output or (b"", b"")
            # With demux=True, the SDK uses None for an empty output stream.
            stdout, stderr = stdout or b"", stderr or b""
            code = result.exit_code
        else:
            created = self.client.api.exec_create(
                container.id,
                command,
                stdin=True,
                stdout=True,
                stderr=True,
                workdir=cwd,
                user=user,
                environment=environment,
            )
            exec_id = created["Id"]
            raw_socket = self.client.api.exec_start(exec_id, socket=True)
            sock = getattr(raw_socket, "_sock", raw_socket)
            payload = input.encode() if isinstance(input, str) else input
            write_error: list[Exception] = []

            # Sending stdin and draining stdout/stderr must happen concurrently:
            # a command can produce output before it consumes all its input.
            def write_stdin() -> None:
                try:
                    if payload:
                        sock.sendall(payload)
                    try:
                        sock.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
                except Exception as error:
                    write_error.append(error)

            writer = threading.Thread(target=write_stdin)
            writer.start()
            stdout, stderr = bytearray(), bytearray()
            try:
                for stream, data in frames_iter(sock, tty=False):
                    if stream == STDOUT:
                        stdout.extend(data)
                    elif stream == STDERR:
                        stderr.extend(data)
            finally:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                response = getattr(raw_socket, "_response", None)
                if response is not None:
                    response.close()
                raw_socket.close()
                writer.join()
            if write_error:
                raise write_error[0]
            code = self.client.api.exec_inspect(exec_id)["ExitCode"]
            stdout, stderr = bytes(stdout), bytes(stderr)
        if text:
            return code, (
                stdout.decode(errors="replace"),
                stderr.decode(errors="replace"),
            )
        return code, (stdout, stderr)

    def exec_command(
        self,
        command: list[str],
        cwd: Optional[str] = None,
        *,
        input: Union[str, bytes, None] = None,
        user: Optional[str] = None,
        environment: Optional[dict[str, str]] = None,
        wait_timeout: Optional[float] = None,
    ) -> DockerExecResult:
        """Execute a buffered command, with stdin closed unless input is supplied.

        String input is encoded as UTF-8; bytes are sent unchanged. A wait
        timeout bounds the client's wait, not the command's lifetime. Enforce
        command deadlines inside the container (for example with ``timeout``).
        Expiration is best-effort: if the worker is complete when checked after
        the timed wait expires, return its result or propagate its exception.
        This is not a strict cutoff for results arriving at the wait boundary.
        On a wait timeout no complete result is available, and the SDK worker
        may still be running; it must not be mistaken for a cancelled exec.
        Do not retry automatically: a stalled transport can retain that worker
        even after an in-container deadline has stopped the command.
        """
        if wait_timeout is not None and (
            not math.isfinite(wait_timeout) or wait_timeout <= 0
        ):
            raise ValueError("wait_timeout must be finite and positive")
        if input is not None and not isinstance(input, (str, bytes)):
            raise TypeError("Docker exec input must be str or bytes")
        workdir = str(cwd or self.sandbox_path)
        self.logger.debug("Executing command in container: %s", command)

        def execute() -> DockerExecResult:
            code, (stdout, stderr) = self._exec(
                command,
                workdir,
                input=input,
                text=False,
                user=user,
                environment=environment,
            )
            return DockerExecResult(code, stdout, stderr)

        if wait_timeout is None:
            return execute()

        result: Future[DockerExecResult] = Future()

        def run() -> None:
            try:
                result.set_result(execute())
            except BaseException as error:
                result.set_exception(error)

        threading.Thread(target=run, daemon=True).start()
        try:
            return result.result(timeout=wait_timeout)
        except FutureTimeoutError:
            # A worker-raised TimeoutError is already an execution failure,
            # rather than evidence that our client wait expired.
            if result.done():
                return result.result()
            raise TimeoutError(
                f"Docker exec did not finish responding within {wait_timeout}s: "
                f"{command!r}. The command was not cancelled; no complete "
                "output or exit code is available."
            ) from None

    def run_cmd_with_timer(
        self, cmd: list[str], desc: str, cwd: Optional[str] = None, **kwargs: Any
    ) -> str:
        from patchwise.ui import events

        show_timer = (
            self.logger.isEnabledFor(logging.INFO) and not events.has_subscribers()
        )
        start = time.monotonic()
        complete = threading.Event()

        def update_timer() -> None:
            while not complete.wait(5):
                elapsed = int(time.monotonic() - start)
                sys.stdout.write(f"\r\033[K{desc}... {elapsed}s elapsed")
                sys.stdout.flush()

        timer = (
            threading.Thread(target=update_timer, daemon=True) if show_timer else None
        )
        if timer is not None:
            timer.start()
        try:
            result = self.exec_command(cmd, cwd=cwd, **kwargs)
        finally:
            complete.set()
            if timer is not None:
                timer.join()
                sys.stdout.write("\r\033[K")
                sys.stdout.flush()
        stdout, stderr = result.stdout_text(), result.stderr_text()
        if stdout:
            self.logger.debug(stdout)
        if stderr:
            self.logger.debug(stderr)
        elapsed = int(time.monotonic() - start)
        self.logger.debug("%s completed in %ss", desc, elapsed)
        return stdout + stderr

    def read_file(self, path: str) -> Union[str, Literal[False]]:
        result = self.exec_command(["cat", path])
        if result.exit_code != 0:
            self.logger.debug(
                "read_file(%s) failed: %s", path, result.stderr_text().strip()
            )
            return False
        return result.stdout_text()

    def write_file(self, path: str, content: str) -> bool:
        result = self.exec_command(["tee", path], input=content)
        if result.exit_code != 0:
            self.logger.debug(
                "write_file(%s) failed: %s", path, result.stderr_text().strip()
            )
            return False
        return True

    def stop_container(self) -> None:
        self.logger.debug("Stopping container %s...", self.container_name)
        try:
            container = self._container()
            container.stop()
            container.remove()
            self.logger.debug("Container %s stopped and removed.", self.container_name)
        except NotFound:
            self.logger.debug("Container %s was already removed.", self.container_name)
        except _DOCKER_ERRORS as error:
            raise _docker_error(
                f"stop container {self.container_name}", error
            ) from error
        finally:
            self._container_object = None
            self._cleanup_overlays()

    @classmethod
    def create_shared_build_volume(cls) -> None:
        client = _docker_client()
        logger = logging.getLogger(f"{PACKAGE_NAME}.{cls.__name__.lower()}")
        try:
            client.volumes.get(cls._build_volume_name)
            logger.debug("Volume %s already exists.", cls._build_volume_name)
        except NotFound:
            client.volumes.create(cls._build_volume_name)
            logger.debug("Volume %s created successfully.", cls._build_volume_name)

    @classmethod
    def initialize_shared_build_volume(
        cls, repo_path: Path, current_commit_sha: str
    ) -> None:
        del repo_path
        if cls.build_volume_initialized:
            return
        cls.create_shared_build_volume()
        client = _docker_client()
        logger = logging.getLogger(f"{PACKAGE_NAME}.{cls.__name__.lower()}")
        name = f"patchwise-init-{current_commit_sha[:8]}-{os.getpid()}"
        ccache_dir = cls.build_dir / ".ccache"

        try:
            try:
                client.containers.get(name).remove(force=True)
            except NotFound:
                pass
            container = client.containers.run(
                "patchwise-base:latest",
                ["tail", "-f", "/dev/null"],
                detach=True,
                name=name,
                network_mode=cls._network_mode,
                volumes=cls._mount(cls._build_volume_name, f"{cls.build_dir}:rw"),
            )
            result = container.exec_run(
                ["mkdir", "-p", str(ccache_dir)],
                user="patchwise",
                demux=True,
            )
            if result.exit_code:
                raise RuntimeError(
                    f"Failed to initialize shared build volume: {result.output}"
                )
            cls.build_volume_initialized = True
        finally:
            try:
                client.containers.get(name).remove(force=True)
            except NotFound:
                pass
            except _DOCKER_ERRORS as error:
                # Preserve an initialization failure; a best-effort cleanup
                # failure should not obscure the operation that caused it.
                logger.warning(
                    "Unable to remove build-volume initialization container %s: %s",
                    name,
                    _error_text(error),
                )

    @classmethod
    def ensure_ts_cache_service(cls) -> None:
        if cls.ts_cache_initialized:
            return
        client = _docker_client()
        logger = logging.getLogger(f"{PACKAGE_NAME}.{cls.__name__.lower()}")
        try:
            container = client.containers.get(cls._ts_cache_container)
            container.reload()
            if container.status != "running":
                container.start()
        except NotFound:
            host, port = redis_address()
            container = client.containers.run(
                "redis:alpine",
                [
                    "redis-server",
                    "--maxmemory",
                    "5gb",
                    "--maxmemory-policy",
                    "allkeys-lru",
                    "--save",
                    "900 1 300 100",
                    "--dir",
                    "/data",
                ],
                detach=True,
                name=cls._ts_cache_container,
                ports={f"{cls._ts_cache_container_port}/tcp": (host, port)},
                volumes=cls._mount(cls._ts_cache_volume, "/data:rw"),
            )
        cls._wait_ts_cache_ready(container)
        logger.debug("ts-cache container %s started.", cls._ts_cache_container)
        cls.ts_cache_initialized = True

    @classmethod
    def _wait_ts_cache_ready(cls, container: Container, timeout: float = 120) -> None:
        deadline = time.monotonic() + timeout
        while True:
            result = container.exec_run(["redis-cli", "ping"], demux=True)
            stdout, stderr = result.output or (b"", b"")
            stdout, stderr = stdout or b"", stderr or b""
            if stdout.strip() == b"PONG":
                return
            if time.monotonic() > deadline:
                raise RuntimeError(
                    f"ts-cache container {cls._ts_cache_container} not ready after {timeout}s: {(stdout + stderr).decode(errors='replace').strip()}"
                )
            time.sleep(1)

    def _run_root(self, command: list[str], *, workdir: Optional[str] = None) -> None:
        result = self._container().exec_run(
            command, user="root", workdir=workdir, demux=True
        )
        if result.exit_code:
            stdout, stderr = result.output or (b"", b"")
            stdout, stderr = stdout or b"", stderr or b""
            raise RuntimeError(
                f"Container command failed ({result.exit_code}): {(stdout + stderr).decode(errors='replace')}"
            )

    def _prepare_kernel_tree(self, *, reset_tree: bool = True) -> None:
        # Trust repositories mounted from the host, whose ownership differs from
        # the container's users.
        self._run_root(["git", "config", "--system", "--add", "safe.directory", "*"])
        if not reset_tree:
            return
        self._run_root(
            ["git", "reset", "--hard", self.commit_sha], workdir=self._git_workdir
        )
        self._run_root(["git", "clean", "-fdx"], workdir=self._git_workdir)
        # Give the agent ownership of the git tree after root performed the reset.
        # TODO: Does resetting outside the container in --mail mode avoid this?
        owned = [self._git_workdir]
        if self._external_git_dir:
            owned.append(str(self._external_git_dir))
        self._run_root(["chown", "-R", "patchwise:patchwise", *owned])

    def _configure_git_identity(self) -> None:
        for key, value in (
            ("user.name", _GIT_COMMITTER["name"]),
            ("user.email", _GIT_COMMITTER["email"]),
        ):
            self._run_root(["git", "config", "--system", key, value])

    def _fix_build_directory_permissions(self) -> None:
        if not self.commit_sha:
            self.logger.warning(
                "No commit SHA available, cannot fix build directory permissions"
            )
            return
        # Create and fix permissions for the commit-specific build directory.
        directory = str(self.build_dir / self.commit_sha)
        self._run_root(["mkdir", "-p", directory])
        self._run_root(["chown", "-R", "patchwise:patchwise", directory])
        self._run_root(["chmod", "-R", "755", directory])


# Global tracking for container orchestration
CONTAINERS_BUILT: dict[str, DockerManager] = {}
