"""The Capsulate environment for Harbor: `harbor run -e harbor_capsulate:CapsulateEnvironment`.

Each trial gets its own Capsulate capsule, a KVM virtual machine, and runs the task's environment there with Docker
Compose, the way Harbor's own VM providers do: Harbor's compose files (build or prebuilt image, resources, mounts,
startup environment, no network) are staged in the capsule, the task image is built or pulled inside it, and commands
run in the main service with `docker compose exec`. Every call goes through the capsule job runner (`_shell.py`), so
a command may run for as long as the trial needs, and a timeout stops its whole process group inside the container.

Environment values never travel in a command line: they are written to a 0600 file in the capsule and read by the
shell that starts `docker compose`, so they stay out of the capsule's command audit trail.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shlex
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar, override

from capsulate import Capsulate, CapsulateError, Capsule
from harbor.constants import MAIN_SERVICE_NAME
from harbor.environments.base import BaseEnvironment, ExecResult
from harbor.environments.capabilities import EnvironmentCapabilities, EnvironmentResourceCapabilities
from harbor.environments.compose_service_ops import ComposeServiceOpsMixin, ComposeServiceTransport
from harbor.environments.definition import require_agent_environment_definition, should_use_prebuilt_docker_image
from harbor.environments.dind_compose import DinDComposeOps
from harbor.environments.docker import (
    COMPOSE_BUILD_PATH,
    COMPOSE_NO_NETWORK_PATH,
    COMPOSE_PREBUILT_PATH,
    ENV_COMPOSE_NAME,
    RESOURCES_COMPOSE_NAME,
    self_bind_mount,
    write_mounts_compose_file,
    write_resources_compose_file,
)
from harbor.environments.docker.compose_env import ComposeInfraEnvVars, legacy_log_mount_env_vars, merge_compose_env
from harbor.environments.docker.docker import _sanitize_docker_compose_project_name, _sanitize_docker_image_name
from harbor.environments.options import EnvironmentOptions
from harbor.environments.tar_transfer import extract_dir_from_bytes, pack_dir_to_bytes, tar_pack_succeeded
from harbor.models.trial.config import ResourceMode, ServiceVolumeConfig
from harbor.utils.env import resolve_env_vars
from pydantic import Field

from harbor_capsulate._docker import DockerError, Project
from harbor_capsulate._shell import CommandError, Result, Shell, capsule_ended

T = TypeVar("T")

ENVIRONMENT_TYPE = "capsulate"
DEFAULT_TEMPLATE = "ubuntu-22.04-headless"
#: Capsule sizes, smallest first: (code, cpus, memory in MiB).
SIZES: tuple[tuple[str, int, int], ...] = (("1c2g", 1, 2048), ("2c4g", 2, 4096), ("4c8g", 4, 8192))
#: How often a running command checks whether Harbor cancelled it (one exec call waits at most this long).
CANCEL_POLL_SEC = 10
#: The most output one command returns (each stream); past it the last bytes are kept.
MAX_OUTPUT_BYTES = 64 << 20
_ROOT = "/harbor"
_COMPOSE_DIR = "compose"
_ENVIRONMENT_DIR = "environment"
_MOUNTS_COMPOSE_NAME = "docker-compose-mounts.json"
#: Seconds a new capsule may take to become active.
CAPSULE_READY_TIMEOUT_SEC = 180
# Runs a program with the variables of an env file: the program is found before the file is read, so a PATH in it
# reaches the program's own environment (and `docker compose exec -e PATH`) without changing which docker runs.
_ENV_SCRIPT = 'f=$1; shift; p=$(command -v "$1") || exit 127; shift; set -a; . "$f" || exit 125; set +a; exec "$p" "$@"'
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
# A timed-out command gets TERM, then KILL 5 seconds later.
_TIMEOUT_ARGV = ("timeout", "-k", "5")


class CapsulateOptions(EnvironmentOptions):
    """Options for `--ek` (environment kwargs)."""

    template: str = Field(
        default_factory=lambda: os.environ.get("CAPSULATE_TEMPLATE") or DEFAULT_TEMPLATE,
        description="Linux template each trial's capsule starts from (Docker from image 2.5.0 on).",
    )
    size: str | None = Field(
        default_factory=lambda: os.environ.get("CAPSULATE_SIZE") or None,
        description="Capsule size (1c2g, 2c4g, 4c8g); by default the smallest that fits the task's cpus and memory.",
    )
    region: str | None = Field(default_factory=lambda: os.environ.get("CAPSULATE_REGION") or None, description="Region id; any.")
    base_url: str | None = Field(default=None, description="Capsulate API address; CAPSULATE_BASE_URL, else https://api.capsulate.dev.")
    compose_up_timeout_sec: int = Field(default=600, description="Seconds docker compose up may take.")
    keep_on_failure: bool = Field(default=False, description="Keep the capsule when start() fails, to look at it.")


def pick_size(cpus: float | None, memory_mb: int | None) -> str:
    """The smallest capsule size with at least ``cpus`` and ``memory_mb``."""
    for code, have_cpus, have_mb in SIZES:
        if (cpus or 0) <= have_cpus and (memory_mb or 0) <= have_mb:
            return code
    largest = SIZES[-1]
    raise ValueError(
        f"the task asks for {cpus} CPUs and {memory_mb} MiB; the largest Capsulate capsule is {largest[0]} "
        f"({largest[1]} CPUs, {largest[2]} MiB). Lower the task's resources with --override-cpus and "
        "--override-memory-mb, or pick a size with --ek size=4c8g."
    )


def _to_exec_result(res: Result) -> ExecResult:
    code = res.exit_code
    if code is None:
        code = 124 if res.timed_out else 137
    return ExecResult(stdout=res.stdout or None, stderr=res.stderr or None, return_code=code)


class _CapsulateComposeOps(DinDComposeOps):
    """Harbor's compose operations for a capsule: the capsule is the Docker host."""

    _env: CapsulateEnvironment
    _SELF_BIND_LOG_DIRS = True
    _CP_FILE_TIMEOUT_SEC = 300
    _CP_DIR_TIMEOUT_SEC = 900

    def __init__(self, env: CapsulateEnvironment) -> None:
        self._env = env
        self._timeout_ok: dict[str, bool] = {}

    @override
    async def _compose_exec(self, subcommand: list[str], timeout_sec: int | None = None) -> ExecResult:
        return _to_exec_result(await self._env._compose_run(subcommand, timeout_sec=timeout_sec))

    @override
    async def _host_exec(self, command: str, timeout_sec: int | None = None) -> ExecResult:
        return await self._env._host_exec(command, timeout_sec=timeout_sec)

    @override
    async def _stage_file_to_host(self, source_path: Path | str, host_path: str) -> None:
        await self._env._upload_file_to_host(source_path, host_path)

    @override
    async def _stage_dir_to_host(self, source_dir: Path | str, host_dir: str) -> None:
        await self._env._upload_dir_to_host(source_dir, host_dir)

    @override
    async def _fetch_file_from_host(self, host_path: str, target_path: Path | str) -> None:
        await self._env._download_file_from_host(host_path, target_path)

    @override
    async def _fetch_dir_from_host(self, host_dir: str, target_dir: Path | str) -> None:
        await self._env._download_dir_from_host(host_dir, target_dir)

    async def _has_timeout(self, service: str) -> bool:
        """Whether the service's image has a `timeout` that takes the arguments `exec` gives it (old BusyBox does not)."""
        known = self._timeout_ok.get(service)
        if known is None:
            res = await self._env._compose_run(["exec", "-T", service, *_TIMEOUT_ARGV, "5", "true"], timeout_sec=60)
            known = res.exit_code == 0
            if res.exit_code in (0, 1, 125, 126, 127):  # a definite answer, not a container that is not up yet
                self._timeout_ok[service] = known
        return known

    @override
    async def exec(
        self,
        command: str,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout_sec: int | None = None,
        user: str | int | None = None,
        *,
        service: str | None = None,
    ) -> ExecResult:
        """A command in a compose service (default: main), under the image's own `timeout` when it has one, so a
        timed-out command's process group stops in the container (`docker compose exec` passes no signal on)."""
        service = service or MAIN_SERVICE_NAME
        parts: list[str] = ["exec", "-T"]
        if cwd:
            parts += ["-w", cwd]
        through_file: dict[str, str] = {}
        for k, v in (env or {}).items():
            if _ENV_NAME.match(k):
                parts += ["-e", k]  # the value comes from the env file (see _compose_run)
                through_file[k] = v
            else:
                parts += ["-e", f"{k}={v}"]  # not a shell name, so it cannot go through the env file
        if user is not None:
            parts += ["-u", str(user)]
        parts.append(service)
        if timeout_sec and await self._has_timeout(service):
            parts += [*_TIMEOUT_ARGV, str(int(timeout_sec))]
        if service == MAIN_SERVICE_NAME:
            parts += ["bash", "-lc" if self._MAIN_LOGIN_SHELL else "-c", command]
        else:
            parts += ["sh", "-c", command]
        res = await self._env._compose_run(parts, timeout_sec=int(timeout_sec) + 15 if timeout_sec else None, extra_env=through_file)
        result = _to_exec_result(res)
        if timeout_sec and (res.timed_out or (res.exit_code in (124, 137) and res.elapsed_sec >= timeout_sec - 1)):
            message = f"Command timed out after {timeout_sec} seconds"
            result = ExecResult(
                stdout=result.stdout,
                stderr=f"{result.stderr}\n{message}" if result.stderr else message,
                return_code=124,
            )
        callback = self._env._output_callback()
        if callback is not None:
            if result.stdout:
                await callback(result.stdout, "stdout")
            if result.stderr:
                await callback(result.stderr, "stderr")
        return result


class CapsulateEnvironment(ComposeServiceOpsMixin, BaseEnvironment):
    """A Harbor environment on a Capsulate capsule. Needs `CAPSULATE_API_KEY`; each trial gets its own capsule."""

    options_model = CapsulateOptions
    options: CapsulateOptions

    @classmethod
    @override
    def preflight(cls, kwargs: dict[str, Any] | None = None) -> None:
        super().preflight(kwargs)
        if not os.environ.get("CAPSULATE_API_KEY", "").strip():
            raise SystemExit("Capsulate needs an API key: export CAPSULATE_API_KEY=... (capsulate.dev, Settings, API & Keys)")

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._use_prebuilt = False
        self._resolved_task_env: dict[str, str] = resolve_env_vars(self.task_env_config.env) if self.task_env_config.env else {}
        self._client: Capsulate | None = None
        self._capsule: Capsule | None = None
        self._shell: Shell | None = None
        self._env_files: dict[str, str] = {}
        self._compose_ops = _CapsulateComposeOps(self)

    @staticmethod
    @override
    def type() -> str:
        return ENVIRONMENT_TYPE

    @property
    @override
    def _uses_compose(self) -> bool:
        return True

    @classmethod
    @override
    def resource_capabilities(cls) -> EnvironmentResourceCapabilities:
        return EnvironmentResourceCapabilities(cpu_limit=True, memory_limit=True)

    @property
    @override
    def capabilities(self) -> EnvironmentCapabilities:
        return EnvironmentCapabilities(disable_internet=True, docker_compose=True)

    @property
    def capsule_id(self) -> str | None:
        """The trial's capsule, once started."""
        return self._capsule.id if self._capsule is not None else None

    @property
    def _environment_docker_compose_path(self) -> Path:
        return self.environment_dir / "docker-compose.yaml"

    @override
    def _validate_definition(self) -> None:
        require_agent_environment_definition(
            self.environment_dir,
            docker_image=self.task_env_config.docker_image,
            extra_docker_compose_paths=self.extra_docker_compose_paths,
        )

    def _size(self) -> str:
        return self.options.size or pick_size(self._effective_cpus, self._effective_memory_mb)

    # --- running things in the capsule ---------------------------------------------------------------------------

    def _require(self) -> Shell:
        if self._shell is None:
            raise RuntimeError("the Capsulate capsule is not running; call start() first")
        return self._shell

    async def _run(self, argv: list[str], *, timeout_sec: int | None, cwd: str | None = "/", stdin: bytes | None = None) -> Result:
        shell = self._require()
        cancel = threading.Event()
        try:
            return await asyncio.to_thread(
                lambda: shell.run(
                    argv,
                    timeout=int(timeout_sec or 0),
                    cwd=cwd,
                    stdin=stdin,
                    max_output=MAX_OUTPUT_BYTES,
                    cancel=cancel,
                    cancel_poll_sec=CANCEL_POLL_SEC,
                )
            )
        except CapsulateError as e:
            if capsule_ended(e):
                raise RuntimeError(
                    f"Capsulate capsule {self.capsule_id} has ended (removed, or past its plan's time limit: 60 minutes on Free)"
                ) from e
            raise
        except BaseException:
            cancel.set()  # Harbor cancelled the step: stop the command in the capsule too
            raise

    async def _thread(self, fn: Callable[[], T]) -> T:
        return await asyncio.to_thread(fn)

    async def _env_file(self, env: dict[str, str]) -> str:
        """A 0600 file in the capsule that sets ``env``, written once per distinct set."""
        text = "".join(f"{k}={shlex.quote(v)}\n" for k, v in sorted(env.items()))
        digest = hashlib.sha256(text.encode()).hexdigest()[:24]
        path = self._env_files.get(digest)
        if path is None:
            path = f"{self._session_dir}/env/{digest}"
            shell = self._require()
            await self._thread(lambda: shell.write(path, text.encode(), mode="0600"))
            self._env_files[digest] = path
        return path

    async def _host_exec(self, command: str, *, cwd: str = "/", timeout_sec: int | None = None) -> ExecResult:
        return _to_exec_result(await self._run(["/bin/sh", "-c", command], timeout_sec=timeout_sec, cwd=cwd))

    def _check(self, res: ExecResult, what: str) -> None:
        if res.return_code != 0:
            raise RuntimeError(f"Capsulate capsule {self.capsule_id}: {what} failed: {res.stdout or ''} {res.stderr or ''}".strip())

    # --- compose -------------------------------------------------------------------------------------------------

    @property
    def _project(self) -> str:
        return _sanitize_docker_compose_project_name(self.session_id)

    @property
    def _session_dir(self) -> str:
        return f"{_ROOT}/{self._project}"

    @property
    def _compose_dir(self) -> str:
        return f"{self._session_dir}/{_COMPOSE_DIR}"

    @property
    def _environment_dir_vm(self) -> str:
        return f"{self._session_dir}/{_ENVIRONMENT_DIR}"

    def _resolve_volumes(self) -> list[ServiceVolumeConfig]:
        return [self_bind_mount(m) if m.get("type") == "bind" else m for m in self._mounts]

    def _compose_infra_env_vars(self) -> dict[str, str]:
        memory_mb = self._effective_memory_mb
        env = ComposeInfraEnvVars(
            main_image_name=_sanitize_docker_image_name(f"hb__{self.environment_name}"),
            context_dir=self._environment_dir_vm,
            prebuilt_image_name=self.task_env_config.docker_image if self._use_prebuilt else None,
            cpus=self._effective_cpus,
            memory=f"{memory_mb}M" if memory_mb else None,
        ).to_env_dict()
        env.update(legacy_log_mount_env_vars(self._resolve_volumes(), host_value="target"))
        return env

    def _compose_env_vars(self) -> dict[str, str]:
        user_env: dict[str, str] = {**self._resolved_task_env, **(self._persistent_env or {})}
        return merge_compose_env(user_env=user_env, infra_env=self._compose_infra_env_vars(), logger=self.logger)

    def _extra_compose_targets(self) -> list[str]:
        return [f"{self._compose_dir}/docker-compose-extra-{i}.yaml" for i, _ in enumerate(self.extra_docker_compose_paths)]

    def _compose_files(self) -> list[str]:
        files = [
            f"{self._compose_dir}/{RESOURCES_COMPOSE_NAME}",
            f"{self._compose_dir}/{'docker-compose-prebuilt.yaml' if self._use_prebuilt else 'docker-compose-build.yaml'}",
        ]
        if self._environment_docker_compose_path.exists():
            files.append(f"{self._environment_dir_vm}/docker-compose.yaml")
        files += self._extra_compose_targets()
        files.append(f"{self._compose_dir}/{_MOUNTS_COMPOSE_NAME}")
        # After the task's own compose file, so the task's [environment.env] wins at the main service's startup.
        files.append(f"{self._compose_dir}/{ENV_COMPOSE_NAME}")
        if self._network_disabled:
            files.append(f"{self._compose_dir}/docker-compose-no-network.yaml")
        return files

    async def _compose_run(
        self, subcommand: list[str], *, timeout_sec: int | None = None, extra_env: dict[str, str] | None = None
    ) -> Result:
        """``docker compose`` for the trial's project. Its variables (Harbor's compose variables, then ``extra_env`` for
        ``exec -e NAME``) are read from an env file in the capsule, so no value is in a command line."""
        argv = ["docker", "compose", "-p", self._project, "--project-directory", self._environment_dir_vm]
        for f in self._compose_files():
            argv += ["-f", f]
        argv += subcommand
        env: dict[str, str] = {}
        for k, v in self._compose_env_vars().items():
            if _ENV_NAME.match(k):
                env[k] = v
            else:
                self.logger.warning(f"Skipping compose variable {k!r}: not a valid variable name")
        env.update(extra_env or {})
        if env:
            argv = ["/bin/sh", "-c", _ENV_SCRIPT, "sh", await self._env_file(env), *argv]
        return await self._run(argv, timeout_sec=timeout_sec)

    async def _compose_exec(self, subcommand: list[str], timeout_sec: int | None = None) -> ExecResult:
        return _to_exec_result(await self._compose_run(subcommand, timeout_sec=timeout_sec))

    async def _stage_resources_compose_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp) / RESOURCES_COMPOSE_NAME
            write_resources_compose_file(
                local,
                cpu_request=self._resource_request_value("cpu", auto_mode=ResourceMode.LIMIT),
                cpu_limit=self._resource_limit_value("cpu", auto_mode=ResourceMode.LIMIT),
                memory_request_mb=self._resource_request_value("memory", auto_mode=ResourceMode.LIMIT),
                memory_limit_mb=self._resource_limit_value("memory", auto_mode=ResourceMode.LIMIT),
            )
            await self._upload_file_to_host(local, f"{self._compose_dir}/{RESOURCES_COMPOSE_NAME}")

    async def _stage_mounts_compose_file(self, volumes: list[ServiceVolumeConfig]) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp) / _MOUNTS_COMPOSE_NAME
            write_mounts_compose_file(local, volumes)
            await self._upload_file_to_host(local, f"{self._compose_dir}/{_MOUNTS_COMPOSE_NAME}")

    async def _start_compose(self, force_build: bool) -> None:
        shell = self._require()
        try:
            await self._thread(lambda: Project(shell, "harbor").wait_ready())
        except DockerError as e:
            raise RuntimeError(str(e)) from e
        prepared = await self._host_exec(
            f"rm -rf {shlex.quote(self._session_dir)} && mkdir -p {shlex.quote(self._compose_dir)} "
            f"{shlex.quote(self._environment_dir_vm)} && chmod 700 {shlex.quote(self._session_dir)}",
            timeout_sec=60,
        )
        self._check(prepared, "preparing the staging folders")
        self._env_files.clear()
        for path in (COMPOSE_BUILD_PATH, COMPOSE_PREBUILT_PATH, COMPOSE_NO_NETWORK_PATH):
            await self._upload_file_to_host(path, f"{self._compose_dir}/{path.name}")
        self._use_prebuilt = should_use_prebuilt_docker_image(
            self.environment_dir, docker_image=self.task_env_config.docker_image, force_build=force_build
        )
        await self._stage_resources_compose_file()
        await self._compose_ops._stage_env_compose_file(self._compose_dir)
        await self._upload_dir_to_host(self.environment_dir, self._environment_dir_vm)
        for source, target in zip(self.extra_docker_compose_paths, self._extra_compose_targets(), strict=True):
            await self._upload_file_to_host(source, target)
        volumes = self._resolve_volumes()
        await self._stage_mounts_compose_file(volumes)
        binds = [v["source"] for v in volumes if v["type"] == "bind"]
        if binds:
            quoted = " ".join(shlex.quote(b) for b in binds)
            self._check(await self._host_exec(f"mkdir -p {quoted} && chmod 777 {quoted}", timeout_sec=60), "preparing the log folders")
        build_timeout = round(self.task_env_config.build_timeout_sec)
        self._check(await self._compose_exec(["build"], timeout_sec=build_timeout), "docker compose build")
        self._check(
            await self._compose_exec(["up", "-d", "--quiet-pull"], timeout_sec=self.options.compose_up_timeout_sec), "docker compose up"
        )
        await self._wait_for_main_container()
        await self._upload_environment_dir_after_start()

    async def _wait_for_main_container(self, timeout_sec: int = 120) -> None:
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            try:
                res = await self._compose_exec(["exec", "-T", MAIN_SERVICE_NAME, "true"], timeout_sec=30)
                if res.return_code == 0:
                    return
            except (CapsulateError, CommandError) as e:
                if isinstance(e, CapsulateError) and capsule_ended(e):
                    raise
                self.logger.debug(f"Main service probe failed, retrying: {e}")
            await asyncio.sleep(2)
        raise RuntimeError(f"the main compose service was not ready in Capsulate capsule {self.capsule_id} after {timeout_sec}s")

    # --- lifecycle -----------------------------------------------------------------------------------------------

    def _make_client(self) -> Capsulate:
        key = os.environ.get("CAPSULATE_API_KEY", "").strip()
        if not key:
            raise RuntimeError("Capsulate needs an API key: export CAPSULATE_API_KEY=...")
        return Capsulate(key, base_url=self.options.base_url or os.environ.get("CAPSULATE_BASE_URL") or None)

    async def _create_capsule(self, size: str) -> None:
        """Create the trial's capsule and wait for it. Harbor may cancel start() at any moment (its build timeout), even
        while the create call is in flight: a capsule that arrives after that is destroyed, never left running."""
        client = self._client
        assert client is not None
        template, region, keep = self.options.template, self.options.region, self.options.keep_on_failure
        logger, make_client = self.logger, self._make_client
        lock = threading.Lock()
        state: dict[str, Any] = {"abandoned": False, "capsule": None}

        def create() -> Capsule:
            try:
                capsule = client.capsules.create(template, size=size, region=region)
            except CapsulateError as e:
                if e.status == 403:
                    raise RuntimeError(
                        "Capsulate refused another capsule (the team's limit of capsules at once, or a size its plan "
                        f"does not include): {e}. Lower --n-concurrent, or buy credits or a plan in the dashboard."
                    ) from e
                raise
            with lock:
                state["capsule"] = capsule
                abandoned = state["abandoned"]
            if abandoned:
                _abandon(capsule.id, keep, logger, make_client)
            return capsule

        try:
            capsule = await asyncio.to_thread(create)
        except BaseException:
            with lock:
                state["abandoned"] = True
                self._capsule = state["capsule"]  # created, then cancelled before we saw it: start() cleans it up
            raise
        self._capsule = capsule
        self.logger.debug(f"Capsulate capsule {capsule.id} ({size}) for {self.session_id}")
        if capsule.status != "ACTIVE":
            await self._thread(lambda: capsule.wait_until_active(timeout=CAPSULE_READY_TIMEOUT_SEC))
        self._shell = Shell(capsule)

    @override
    async def start(self, force_build: bool) -> None:
        size = self._size()
        self._client = self._make_client()
        try:
            await self._create_capsule(size)
            await self._start_compose(force_build)
        except BaseException:
            # BaseException: Harbor's build timeout cancels start() with CancelledError.
            if self._capsule is not None and self.options.keep_on_failure:
                self.logger.warning(f"Keeping Capsulate capsule {self.capsule_id} after a failed start (keep_on_failure)")
                self._forget()
            else:
                await self._destroy()
            await self._close_client()
            raise

    @override
    async def stop(self, delete: bool) -> None:
        if self._capsule is not None:
            if delete:
                await self._destroy()
            else:
                self.logger.warning(f"Keeping Capsulate capsule {self.capsule_id} (delete=False): destroy it in the dashboard")
                self._forget()
        await self._close_client()

    def _forget(self) -> None:
        self._capsule = None
        self._shell = None

    async def _destroy(self) -> None:
        capsule = self._capsule
        self._forget()
        if capsule is None:
            return
        try:
            await asyncio.shield(self._thread(capsule.destroy))
        except CapsulateError as e:
            if not capsule_ended(e):
                self.logger.error(f"Could not destroy Capsulate capsule {capsule.id}: {e}")

    async def _close_client(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await self._thread(client.close)

    # --- files between this machine and the capsule ----------------------------------------------------------------

    async def _upload_file_to_host(self, source_path: Path | str, target_path: str) -> None:
        data = await self._thread(Path(source_path).read_bytes)
        shell = self._require()
        mode = oct(os.stat(source_path).st_mode & 0o777)[2:].rjust(4, "0")
        await self._thread(lambda: shell.write(target_path, data, mode=mode))

    async def _upload_dir_to_host(self, source_dir: Path | str, target_dir: str) -> None:
        source = Path(source_dir)
        if not source.is_dir():
            self.logger.warning(f"No files to upload from {source}")
            return
        archive = f"{_ROOT}/.transfer/{uuid.uuid4().hex}.tar.gz"
        data = (await self._thread(lambda: pack_dir_to_bytes(source, compress=True, include_root=False))).getvalue()
        shell = self._require()
        await self._thread(lambda: shell.write(archive, data, mode="0600"))
        res = await self._host_exec(
            f"mkdir -p {shlex.quote(target_dir)} && tar -xzf {shlex.quote(archive)} --no-same-owner -C {shlex.quote(target_dir)}; "
            f"rc=$?; rm -f {shlex.quote(archive)}; exit $rc",
            timeout_sec=900,
        )
        self._check(res, f"unpacking {source} into {target_dir}")

    async def _download_file_from_host(self, host_path: str, target_path: Path | str) -> None:
        shell = self._require()
        try:
            data = await self._thread(lambda: shell.read(host_path))
        except (CapsulateError, CommandError) as e:
            if isinstance(e, CapsulateError) and capsule_ended(e):
                raise
            raise FileNotFoundError(f"Could not read {host_path} in Capsulate capsule {self.capsule_id}: {e}") from e
        target = Path(target_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        await self._thread(lambda: target.write_bytes(data))

    async def _download_dir_from_host(self, host_dir: str, target_dir: Path | str) -> None:
        archive = f"{_ROOT}/.transfer/{uuid.uuid4().hex}.tar.gz"
        res = await self._host_exec(
            f"mkdir -p {shlex.quote(_ROOT)}/.transfer && tar -czf {shlex.quote(archive)} -C {shlex.quote(host_dir)} .",
            timeout_sec=900,
        )
        try:
            if not tar_pack_succeeded(res.return_code, stderr=res.stderr, logger=self.logger):
                raise RuntimeError(f"Could not pack {host_dir} in Capsulate capsule {self.capsule_id}: {res.stderr}")
            shell = self._require()
            data = await self._thread(lambda: shell.read(archive))
            Path(target_dir).mkdir(parents=True, exist_ok=True)
            await self._thread(lambda: extract_dir_from_bytes(data, target_dir))
        finally:
            await self._host_exec(f"rm -f {shlex.quote(archive)}", timeout_sec=60)

    # --- Harbor's surface -----------------------------------------------------------------------------------------

    @override
    async def upload_file(self, source_path: Path | str, target_path: str) -> None:
        await self._compose_ops.upload_file(source_path, target_path)

    @override
    async def upload_dir(self, source_dir: Path | str, target_dir: str) -> None:
        await self._compose_ops.upload_dir(source_dir, target_dir)

    @override
    async def download_file(self, source_path: str, target_path: Path | str) -> None:
        await self._compose_ops.download_file(source_path, target_path)

    @override
    async def download_dir(self, source_dir: str, target_dir: Path | str) -> None:
        await self._compose_ops.download_dir(source_dir, target_dir)

    @override
    async def exec(
        self,
        command: str,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout_sec: int | None = None,
        user: str | int | None = None,
    ) -> ExecResult:
        return await self._compose_ops.exec(
            command,
            cwd=cwd or self.task_env_config.workdir,
            env=self._merge_env(env),
            timeout_sec=timeout_sec,
            user=self._resolve_user(user),
        )

    @override
    def _compose_service_transport(self, service: str | None) -> ComposeServiceTransport:
        return self._compose_ops


def _abandon(capsule_id: str, keep: bool, logger: Any, make_client: Callable[[], Capsulate]) -> None:
    """A capsule whose create answered after Harbor gave up on the trial: destroy it (or say where it is)."""
    if keep:
        logger.warning(f"Keeping Capsulate capsule {capsule_id} created after the trial was cancelled (keep_on_failure)")
        return
    try:
        with make_client() as client:
            client.capsules.destroy(capsule_id)
    except CapsulateError as e:
        if not capsule_ended(e):
            logger.error(f"Could not destroy Capsulate capsule {capsule_id}: {e}")


__all__ = ["CAPSULE_READY_TIMEOUT_SEC", "CapsulateEnvironment", "CapsulateOptions", "pick_size"]
