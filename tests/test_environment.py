"""The Capsulate environment without Docker: options, sizes, the API key, refusals and cancellation."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import fake_api
import pytest
from conftest import make_env
from harbor.models.task.config import EnvironmentConfig

from harbor_capsulate import CapsulateEnvironment, CapsulateOptions, pick_size
from harbor_capsulate._docker import DockerError, Project


def creates(api: fake_api.FakeApi) -> list[dict[str, Any]]:
    return [b for m, p, b in api.calls if m == "POST" and p == "/sessions"]


def destroys(api: fake_api.FakeApi) -> list[str]:
    return [p for m, p, _ in api.calls if m == "DELETE" and p.startswith("/sessions/") and p.count("/") == 2]


@pytest.mark.parametrize(
    ("cpus", "memory_mb", "size"),
    [
        (None, None, "1c2g"),
        (1, 2048, "1c2g"),
        (1, 2049, "2c4g"),
        (2, 1024, "2c4g"),
        (0.5, 512, "1c2g"),
        (3, 4096, "4c8g"),
        (4, 8192, "4c8g"),
    ],
)
def test_pick_size(cpus: float | None, memory_mb: int | None, size: str) -> None:
    assert pick_size(cpus, memory_mb) == size


def test_pick_size_beyond_the_largest() -> None:
    with pytest.raises(ValueError, match="largest Capsulate capsule is 4c8g"):
        pick_size(8, 16384)


def test_identity_and_capabilities(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    assert CapsulateEnvironment.type() == "capsulate"
    caps = env.capabilities
    assert caps.docker_compose and caps.disable_internet
    assert not caps.gpus and not caps.ssh and not caps.mounted
    assert env.capsule_id is None


def test_options_default_from_the_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert make_env(tmp_path / "a").options.template == "ubuntu-22.04-headless"
    monkeypatch.setenv("CAPSULATE_TEMPLATE", "ubuntu-24.04-headless")
    monkeypatch.setenv("CAPSULATE_SIZE", "2c4g")
    env = make_env(tmp_path / "b")
    assert (env.options.template, env.options.size, env.options.region) == ("ubuntu-24.04-headless", "2c4g", None)
    env = make_env(tmp_path / "c", template="ubuntu-22.04-headless", size="4c8g", region="eu")
    assert (env.options.template, env.options.size, env.options.region) == ("ubuntu-22.04-headless", "4c8g", "eu")


def test_unknown_option_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="snapshot_name"):
        make_env(tmp_path, snapshot_name="x")


def test_options_schema_lists_the_options() -> None:
    props = CapsulateEnvironment.options_schema()["properties"]
    assert {"template", "size", "region", "base_url", "compose_up_timeout_sec", "keep_on_failure"} <= set(props)
    assert CapsulateOptions().compose_up_timeout_sec == 600


def test_preflight_needs_a_key(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(SystemExit, match="CAPSULATE_API_KEY"):
        CapsulateEnvironment.preflight({})
    monkeypatch.setenv("CAPSULATE_API_KEY", "cap_live_x")
    CapsulateEnvironment.preflight({"template": "ubuntu-22.04-headless"})
    with pytest.raises(ValueError):
        CapsulateEnvironment.preflight({"nope": 1})


def test_a_task_needs_a_dockerfile_compose_file_or_image(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        make_env(tmp_path, dockerfile=None)
    make_env(tmp_path / "img", dockerfile=None, config=EnvironmentConfig(docker_image="buildpack-deps:bookworm-scm"))


async def test_the_size_follows_the_task(tmp_path: Path, api: fake_api.FakeApi, monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_compose(self: CapsulateEnvironment, force_build: bool) -> None:
        return None

    monkeypatch.setattr(CapsulateEnvironment, "_start_compose", no_compose)
    env = make_env(tmp_path / "a", config=EnvironmentConfig(cpus=2, memory_mb=3000))
    await env.start(force_build=False)
    assert creates(api)[-1]["size"] == "2c4g"
    assert creates(api)[-1]["templateId"] == "ubuntu-22.04-headless"
    await env.stop(delete=True)
    env = make_env(tmp_path / "b", config=EnvironmentConfig(cpus=8, memory_mb=3000), size="4c8g")
    await env.start(force_build=False)
    assert creates(api)[-1]["size"] == "4c8g"
    await env.stop(delete=True)
    assert len(destroys(api)) == 2
    with pytest.raises(ValueError, match="--override-cpus"):
        await make_env(tmp_path / "c", config=EnvironmentConfig(cpus=8, memory_mb=3000)).start(force_build=False)


async def test_a_refused_launch_says_what_to_do(tmp_path: Path, api: fake_api.FakeApi) -> None:
    api.fail_next("POST", "/sessions", 403, {"error": "concurrent capsule limit reached"})
    env = make_env(tmp_path)
    with pytest.raises(RuntimeError, match="Lower --n-concurrent"):
        await env.start(force_build=False)
    assert env.capsule_id is None and not destroys(api)


async def test_a_template_without_docker_is_destroyed(tmp_path: Path, api: fake_api.FakeApi, monkeypatch: pytest.MonkeyPatch) -> None:
    def no_docker(self: Any, timeout: float = 180) -> None:
        raise DockerError("capsule x has no Docker: use a Linux template from image 2.5.0 on, such as ubuntu-22.04-headless")

    monkeypatch.setattr(Project, "wait_ready", no_docker)
    env = make_env(tmp_path)
    with pytest.raises(RuntimeError, match="has no Docker"):
        await env.start(force_build=False)
    assert len(destroys(api)) == 1 and env.capsule_id is None


async def test_keep_on_failure_keeps_the_capsule(tmp_path: Path, api: fake_api.FakeApi, monkeypatch: pytest.MonkeyPatch) -> None:
    def no_docker(self: Any, timeout: float = 180) -> None:
        raise DockerError("no Docker")

    monkeypatch.setattr(Project, "wait_ready", no_docker)
    env = make_env(tmp_path, keep_on_failure=True)
    with pytest.raises(RuntimeError):
        await env.start(force_build=False)
    await env.stop(delete=True)  # Harbor stops a trial whose start failed; the kept capsule stays
    assert not destroys(api)
    assert len(creates(api)) == 1


async def test_a_capsule_created_after_a_cancelled_start_is_destroyed(
    tmp_path: Path, api: fake_api.FakeApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Harbor's build timeout cancels start(); a create still in flight must not leave a capsule running."""
    route = api._route

    def slow_create(method: str, path: str, query: dict[str, str], body: Any) -> tuple[int, Any]:
        if method == "POST" and path == "/sessions":
            time.sleep(1.0)
        return route(method, path, query, body)

    monkeypatch.setattr(api, "_route", slow_create)
    env = make_env(tmp_path)
    task = asyncio.create_task(env.start(force_build=False))
    await asyncio.sleep(0.3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    for _ in range(50):
        if destroys(api):
            break
        await asyncio.sleep(0.1)
    assert len(creates(api)) == 1
    assert len(destroys(api)) == 1
    assert env.capsule_id is None


async def test_a_capsule_past_its_time_limit_is_named(tmp_path: Path, api: fake_api.FakeApi, monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_compose(self: CapsulateEnvironment, force_build: bool) -> None:
        return None

    monkeypatch.setattr(CapsulateEnvironment, "_start_compose", no_compose)
    env = make_env(tmp_path)
    await env.start(force_build=False)
    assert env.capsule_id is not None
    api.expire(env.capsule_id)
    with pytest.raises(RuntimeError, match="has ended"):
        await env._host_exec("true", timeout_sec=10)
    await env.stop(delete=True)  # the API answers 409 for an ended capsule; stop() stays quiet


async def test_stop_without_delete_keeps_the_capsule(tmp_path: Path, api: fake_api.FakeApi, monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_compose(self: CapsulateEnvironment, force_build: bool) -> None:
        return None

    monkeypatch.setattr(CapsulateEnvironment, "_start_compose", no_compose)
    env = make_env(tmp_path)
    await env.start(force_build=False)
    await env.stop(delete=False)
    assert not destroys(api) and env.capsule_id is None
    await env.stop(delete=True)  # a second stop does nothing
    assert not destroys(api)
