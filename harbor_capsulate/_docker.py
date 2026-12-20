"""Docker inside a capsule: a compose project uploaded, built and started in the capsule, and commands in its containers.

Linux capsules have Docker from image 2.5.0 on: its storage on the capsule's own disk, the daemon started on first
use, Docker Hub pulls through mirror.gcr.io. Everything here runs through ``Shell`` (``_shell.py``), so builds and
commands of any length work. Kept the same in every Capsulate integration package that runs Docker tasks.
"""

from __future__ import annotations

import gzip
import io
import json
import posixpath
import re
import tarfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from ._shell import Result, Shell

#: Where compose projects live in the capsule (its own disk, root only).
COMPOSE_ROOT = "/var/lib/capsulate-compose"
#: The largest build context sent to a capsule (a gzipped tar).
MAX_CONTEXT_BYTES = 1 << 30
_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SKIP_DIRS = {".git"}


class DockerError(Exception):
    """Docker in the capsule failed: no Docker in its image, or a build, pull or start that failed (the message says
    which, with the end of Docker's output)."""


@dataclass(frozen=True)
class Container:
    service: str
    id: str
    running: bool
    #: The image's working directory (``/`` when it sets none).
    working_dir: str
    #: The image's user (``root`` when it sets none).
    user: str


def pack(root: Path | None, extra: Mapping[str, bytes] | None = None) -> bytes:
    """``root`` (every file under it but ``.git`` folders) and ``extra`` files (relative path to bytes) as a gzipped
    tar. The same files give the same bytes, so a digest of it names the build context."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:
        if root is not None:
            for path in sorted(_walk(root)):
                tar.add(str(path), arcname=path.relative_to(root).as_posix(), recursive=False, filter=_plain)
        for name, data in sorted((extra or {}).items()):
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o644
            tar.addfile(info, io.BytesIO(data))
    out = io.BytesIO()
    with gzip.GzipFile(fileobj=out, mode="wb", mtime=0, compresslevel=6) as gz:
        gz.write(raw.getvalue())
    data = out.getvalue()
    if len(data) > MAX_CONTEXT_BYTES:
        raise DockerError(f"the build context under {root} is {len(data)} bytes compressed, over {MAX_CONTEXT_BYTES}")
    return data


def _walk(root: Path) -> list[Path]:
    found: list[Path] = []
    for path in root.iterdir():
        if path.is_dir() and not path.is_symlink():
            if path.name in _SKIP_DIRS:
                continue
            found.append(path)
            found.extend(_walk(path))
        else:
            found.append(path)
    return found


def _plain(info: tarfile.TarInfo) -> tarfile.TarInfo:
    info.uid = info.gid = 0
    info.uname = info.gname = "root"
    return info


def exec_argv(
    container: str,
    argv: Sequence[str],
    *,
    user: str | None = None,
    cwd: str | None = None,
    env: Mapping[str, str] | None = None,
    stdin: bool = False,
    timeout: int | None = None,
    timeout_bin: str | None = "/usr/bin/timeout",
) -> list[str]:
    """``docker exec`` of ``argv`` in ``container``. With ``timeout`` and ``timeout_bin``, the command runs under the
    image's own ``timeout``, which stops its whole process group in the container (``docker exec`` does not pass a
    signal on, so killing the client alone would leave the command running)."""
    out = ["docker", "exec"]
    if stdin:
        out.append("--interactive")
    if user:
        out += ["--user", user]
    if cwd:
        out += ["--workdir", cwd]
    for k, v in (env or {}).items():
        if not _ENV_NAME.match(k):
            raise ValueError(f"invalid environment variable name: {k!r}")
        out += ["--env", f"{k}={v}"]
    out.append(container)
    if timeout and timeout_bin:
        out += [timeout_bin, "-k", "5s", f"{int(timeout)}s"]
    return out + [str(a) for a in argv]


class Project:
    """One compose project in a capsule: its files under ``COMPOSE_ROOT/<name>``, its containers named by compose."""

    def __init__(
        self,
        shell: Shell,
        name: str,
        *,
        compose_file: str = "compose.yaml",
        env: Mapping[str, str] | None = None,
        root: str | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not _NAME.match(name):
            raise ValueError(f"invalid compose project name: {name!r}")
        for k in env or {}:
            if not _ENV_NAME.match(k):
                raise ValueError(f"invalid environment variable name: {k!r}")
        self.shell = shell
        self.name = name
        self.dir = posixpath.join(root or COMPOSE_ROOT, name)
        #: The compose file, relative to ``dir``; relative paths in it resolve against its own folder.
        self.compose_file = compose_file
        self.env = dict(env or {})
        self._sleep = sleep
        self._has_timeout: dict[str, bool] = {}

    @property
    def _capsule(self) -> str:
        return str(getattr(self.shell.capsule, "id", "?"))

    def _check(self, res: Result, what: str, timeout: int) -> Result:
        if res.timed_out:
            raise DockerError(f"capsule {self._capsule}: {what} took longer than {timeout} seconds")
        if res.exit_code != 0:
            tail = (res.stderr.strip() or res.stdout.strip())[-3000:]
            raise DockerError(f"capsule {self._capsule}: could not {what} (exit {res.exit_code}):\n{tail}")
        return res

    def wait_ready(self, timeout: float = 180) -> None:
        """Wait for the capsule's Docker daemon, which starts on first use."""
        deadline = time.monotonic() + timeout
        while True:
            res = self.shell.run(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=60)
            if res.exit_code == 0 and res.stdout.strip():
                return
            if res.exit_code == 127:
                raise DockerError(
                    f"capsule {self._capsule} has no Docker: use a Linux template from image 2.5.0 on, such as ubuntu-22.04-headless"
                )
            if time.monotonic() > deadline:
                raise DockerError(f"capsule {self._capsule}: Docker did not start: {(res.stderr or res.stdout).strip()[-1000:]}")
            self._sleep(2)

    def upload(self, archive: bytes) -> None:
        """Replace the project's files with ``archive`` (from ``pack``)."""
        tgz = self.dir + ".tgz"
        self.shell.write(tgz, archive, mode="0600")
        script = 'rm -rf -- "$1" && mkdir -p -- "$1" && tar -xzf "$2" -C "$1" --no-same-owner && rm -f -- "$2"'
        self._check(self.shell.run(["/bin/sh", "-c", script, "sh", self.dir, tgz], timeout=900), "unpack the build context", 900)

    def compose(self, *args: str, timeout: int = 600, max_output: int = 4 << 20) -> Result:
        """``docker compose`` with this project's name, folder, file and variables."""
        file = posixpath.join(self.dir, self.compose_file)
        argv = ["docker", "compose", "--project-name", self.name, "--project-directory", posixpath.dirname(file), "--file", file]
        if self.env:
            argv = ["/usr/bin/env", "--", *(f"{k}={v}" for k, v in self.env.items()), *argv]
        return self.shell.run([*argv, *args], cwd=self.dir, timeout=timeout, max_output=max_output)

    def services(self) -> dict[str, dict[str, object]]:
        """The services as compose resolves them (variables filled in, ``x-`` keys kept)."""
        res = self._check(self.compose("config", "--format", "json", timeout=120), "read the compose file", 120)
        try:
            services = json.loads(res.stdout).get("services") or {}
        except ValueError as e:
            raise DockerError(f"capsule {self._capsule}: docker compose config gave no JSON: {res.stdout[:300]}") from e
        return {str(k): dict(v or {}) for k, v in services.items()}

    def build(self, timeout: int = 3600) -> None:
        self._check(self.compose("build", timeout=timeout), "build the images", timeout)

    def pull(self, timeout: int = 1800) -> None:
        """Pull the images of services that are not built here."""
        self._check(self.compose("pull", "--ignore-buildable", "--quiet", timeout=timeout), "pull the images", timeout)

    def up(self, timeout: int = 600) -> Result:
        """Start every service (images built or pulled when missing) and wait until they run, or are healthy.

        The result is not checked: ``--wait`` also fails when a service exits as designed (docker/compose#10596), so
        callers look at ``containers()`` and use the end of this output when none runs."""
        return self.compose("up", "--detach", "--wait", "--wait-timeout", str(timeout), "--quiet-pull", timeout=timeout + 60)

    def containers(self) -> dict[str, Container]:
        """The project's containers by service, with each image's working directory and user."""
        label = f"label=com.docker.compose.project={self.name}"
        fmt = '{{.ID}} {{.State}} {{.Label "com.docker.compose.service"}}'
        listed = self.shell.run(["docker", "ps", "--all", "--filter", label, "--format", fmt], timeout=60)
        res = self._check(listed, "list the containers", 60)
        rows = [line.split() for line in res.stdout.splitlines() if len(line.split()) == 3]
        if not rows:
            return {}
        ids = [r[0] for r in rows]
        res = self._check(
            self.shell.run(["docker", "inspect", "--format", "{{json .Config}}", *ids], timeout=60), "inspect the containers", 60
        )
        configs = [json.loads(line) for line in res.stdout.splitlines() if line.strip()]
        out: dict[str, Container] = {}
        for (cid, state, service), config in zip(rows, configs, strict=True):
            out[service] = Container(
                service=service,
                id=cid,
                running=state == "running",
                working_dir=str(config.get("WorkingDir") or "/"),
                user=str(config.get("User") or "root"),
            )
        return out

    def has_timeout(self, container: str) -> bool:
        """Whether the container's image has ``/usr/bin/timeout`` (asked once per container)."""
        if container not in self._has_timeout:
            res = self.shell.run(["docker", "exec", container, "/usr/bin/timeout", "5", "true"], timeout=60)
            self._has_timeout[container] = res.exit_code == 0
        return self._has_timeout[container]

    def settle(self) -> None:
        """Flush the capsule's disk, so a snapshot taken next holds the built images whole."""
        self.shell.run(["sync"], timeout=300)
