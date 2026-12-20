"""The environment end to end on the stand-in API: the capsule is this machine, so its Docker builds and runs the task's
containers. These tests skip without Docker."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from pathlib import Path

import fake_api
import pytest
from conftest import IMAGE, compose_down, docker_works, make_env
from harbor.models.task.config import EnvironmentConfig, NetworkMode, NetworkPolicy

from harbor_capsulate import CapsulateEnvironment

needs_docker = pytest.mark.skipif(not docker_works(), reason="needs Docker on this machine")
pytestmark = needs_docker

SIDECAR = f"""services:
  helper:
    image: {IMAGE}
    command: ["sh", "-c", "echo ready > /srv/state; sleep infinity"]
    working_dir: /srv
"""


def compose_calls(api: fake_api.FakeApi) -> list[list[str]]:
    """The docker compose command lines the environment ran (after the env-file wrapper)."""
    out = []
    for cmd in api.execs():
        joined = " ".join(cmd)
        if "docker" in cmd and "compose" in cmd:
            out.append(cmd[cmd.index("docker") :])
        elif "compose" in joined and "capsulate-job" not in joined:
            out.append(cmd)
    return out


@pytest.fixture
async def started(tmp_path: Path, api: fake_api.FakeApi) -> AsyncIterator[CapsulateEnvironment]:
    env = make_env(tmp_path, compose=SIDECAR, config=EnvironmentConfig(cpus=1, memory_mb=1024, env={"TASK_GREETING": "hello"}))
    try:
        await env.start(force_build=False)
        yield env
    finally:
        await env.stop(delete=True)
        compose_down(env._project)


async def test_commands_run_in_the_main_service(started: CapsulateEnvironment, api: fake_api.FakeApi) -> None:
    env = started
    res = await env.exec("echo out; echo err >&2; pwd; exit 3")
    assert res.return_code == 3
    assert res.stdout == "out\n/app\n"
    assert res.stderr == "err\n"
    assert (await env.exec("pwd", cwd="/tmp")).stdout == "/tmp\n"
    assert (await env.exec("id -un", user="nobody")).stdout == "nobody\n"
    assert (await env.exec('printf %s "$TASK_GREETING"')).stdout == "hello"  # [environment.env] at the service's start
    assert await env.is_dir("/app") and not await env.is_file("/app")
    assert env.capsule_id is not None
    assert [b["size"] for m, p, b in api.calls if m == "POST" and p == "/sessions"] == ["1c2g"]


async def test_environment_values_stay_out_of_command_lines(started: CapsulateEnvironment, api: fake_api.FakeApi) -> None:
    env = started
    secret = "s3cr3t value with 'quotes', $HOME and\na second line"
    res = await env.exec('printf %s "$API_TOKEN"', env={"API_TOKEN": secret})
    assert res.return_code == 0 and res.stdout == secret
    with env.scoped_exec_env({"SCOPED": "scoped-value-77"}):
        assert (await env.exec('printf %s "$SCOPED"')).stdout == "scoped-value-77"
    lines = [" ".join(cmd) for cmd in api.execs()]
    assert not [line for line in lines if "s3cr3t" in line or "scoped-value-77" in line or "TASK_GREETING=" in line]
    # A PATH in the command's environment reaches the container (the login shell's profile may then change it), and
    # docker compose in the capsule is still found.
    res = await env.exec("tr '\\0' '\\n' < /proc/$$/environ | grep '^PATH='", env={"PATH": "/opt/tool/bin:/usr/bin:/bin"})
    assert (res.return_code, res.stdout) == (0, "PATH=/opt/tool/bin:/usr/bin:/bin\n")


async def test_a_timeout_stops_the_command_in_the_container(started: CapsulateEnvironment) -> None:
    env = started
    t0 = time.monotonic()
    res = await env.exec("echo started; sleep 300", timeout_sec=3)
    assert time.monotonic() - t0 < 30
    assert res.return_code == 124
    assert res.stdout == "started\n"
    assert res.stderr is not None and "timed out after 3 seconds" in res.stderr
    left = await env.exec("ps -eo args | grep -c '^sleep 300' || true")
    assert left.stdout == "0\n"


async def test_files_both_ways(started: CapsulateEnvironment, tmp_path: Path) -> None:
    env = started
    src = tmp_path / "src"
    (src / "nested" / "deeper").mkdir(parents=True)
    (src / "a.txt").write_text("alpha")
    (src / "nested" / "deeper" / "b.bin").write_bytes(bytes(range(256)) * 64)
    (src / "run.sh").write_text("#!/bin/sh\necho ran\n")
    (src / "run.sh").chmod(0o755)
    assert (await env.exec("mkdir -p /work/one")).return_code == 0  # as with Harbor's Docker, the parent must exist
    await env.upload_dir(src, "/work/up")
    assert (await env.exec("cat /work/up/a.txt; /work/up/run.sh")).stdout == "alpharan\n"
    await env.upload_file(src / "a.txt", "/work/one/a-copy.txt")
    assert (await env.exec("cat /work/one/a-copy.txt")).stdout == "alpha"
    out = tmp_path / "out"
    await env.download_file("/work/up/nested/deeper/b.bin", out / "b.bin")
    assert (out / "b.bin").read_bytes() == bytes(range(256)) * 64
    await env.download_dir("/work/up", out / "dir")
    assert (out / "dir" / "a.txt").read_text() == "alpha"
    assert (out / "dir" / "nested" / "deeper" / "b.bin").read_bytes() == bytes(range(256)) * 64
    with pytest.raises((FileNotFoundError, RuntimeError)):
        await env.download_file("/work/nope.txt", out / "nope.txt")


async def test_log_folders_come_straight_from_the_capsule(started: CapsulateEnvironment, api: fake_api.FakeApi, tmp_path: Path) -> None:
    """The log folders are bound into the main service at the same path, so they are read without docker compose cp."""
    env = started
    agent_logs = str(tmp_path / "logs" / "agent")
    res = await env.exec(f"mkdir -p {agent_logs}/sub && echo trajectory > {agent_logs}/sub/t.txt", user="nobody")
    assert res.return_code == 0, res
    before = len(compose_calls(api))
    await env.download_dir(agent_logs, tmp_path / "got")
    assert (tmp_path / "got" / "sub" / "t.txt").read_text() == "trajectory\n"
    assert not [c for c in compose_calls(api)[before:] if "cp" in c]


async def test_sidecar_services(started: CapsulateEnvironment, tmp_path: Path) -> None:
    env = started
    res = await env.service_exec("cat state; pwd", service="helper")
    assert (res.return_code, res.stdout) == (0, "ready\n/srv\n")
    await env.service_download_file("/srv/state", tmp_path / "state", service="helper")
    assert (tmp_path / "state").read_text() == "ready\n"
    await env.stop_service("helper")
    assert (await env.service_exec("true", service="helper")).return_code != 0


async def test_no_network(tmp_path: Path, api: fake_api.FakeApi) -> None:
    env = make_env(tmp_path, network_policy=NetworkPolicy(network_mode=NetworkMode.NO_NETWORK))
    try:
        await env.start(force_build=False)
        assert (await env.exec("ls /sys/class/net")).stdout == "lo\n"
    finally:
        await env.stop(delete=True)
        compose_down(env._project)


async def test_prebuilt_image_gets_the_environment_folder(tmp_path: Path, api: fake_api.FakeApi) -> None:
    config = EnvironmentConfig(docker_image=IMAGE, workdir="/task", cpus=1, memory_mb=1024)
    env = make_env(tmp_path, dockerfile=None, files={"data/input.txt": "42\n"}, config=config, session_id="prebuilt__xyz")
    try:
        await env.start(force_build=False)
        assert env._use_prebuilt
        assert (await env.exec("cat data/input.txt")).stdout == "42\n"
    finally:
        await env.stop(delete=True)
        compose_down(env._project)


async def test_a_failed_build_destroys_the_capsule(tmp_path: Path, api: fake_api.FakeApi) -> None:
    env = make_env(tmp_path, dockerfile=f"FROM {IMAGE}\nRUN exit 7\n", session_id="broken__xyz")
    try:
        with pytest.raises(RuntimeError, match="docker compose build failed"):
            await env.start(force_build=False)
        assert [p for m, p, _ in api.calls if m == "DELETE"] == ["/sessions/sess-fake-1"]
        assert env.capsule_id is None
    finally:
        compose_down(env._project)
