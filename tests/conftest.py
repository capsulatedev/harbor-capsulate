from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from harbor.models.task.config import EnvironmentConfig
from harbor.models.trial.paths import TrialPaths

# tests/fake_api.py is imported by name.
sys.path.insert(0, str(Path(__file__).parent))

import fake_api  # noqa: E402

import harbor_capsulate.environment as env_mod  # noqa: E402
from harbor_capsulate import CapsulateEnvironment  # noqa: E402

LIVE = os.environ.get("CAPSULATE_LIVE") == "1" and bool(os.environ.get("CAPSULATE_API_KEY"))
skip_unless_live = pytest.mark.skipif(
    not LIVE, reason="live test: set CAPSULATE_LIVE=1 and CAPSULATE_API_KEY (it launches capsules and spends a few credits)"
)
#: The image of the Docker tests: Debian with bash, ps and coreutils (pulled once; no package mirror needed).
IMAGE = "buildpack-deps:bookworm-scm"
DOCKERFILE = f"FROM {IMAGE}\nWORKDIR /app\n"


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    """Outside the live tests there is no real key, and the capsule's staging folders go to a temporary folder."""
    for name in ("CAPSULATE_TEMPLATE", "CAPSULATE_SIZE", "CAPSULATE_REGION"):
        monkeypatch.delenv(name, raising=False)
    if request.node.get_closest_marker("live"):
        return
    monkeypatch.delenv("CAPSULATE_API_KEY", raising=False)
    monkeypatch.delenv("CAPSULATE_BASE_URL", raising=False)
    monkeypatch.setattr(env_mod, "_ROOT", str(tmp_path / "harbor-root"))


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> Iterator[fake_api.FakeApi]:
    """A stand-in Capsulate API; every client the environment builds talks to it."""
    fake = fake_api.FakeApi()

    def client(api_key: str, base_url: str | None = None) -> Any:
        assert api_key == fake_api.KEY
        return fake.client()

    monkeypatch.setattr(env_mod, "Capsulate", client)
    monkeypatch.setenv("CAPSULATE_API_KEY", fake_api.KEY)
    yield fake


def make_env(
    root: Path,
    *,
    dockerfile: str | None = DOCKERFILE,
    compose: str | None = None,
    files: dict[str, str] | None = None,
    config: EnvironmentConfig | None = None,
    session_id: str = "hello__abc123",
    log_mounts: bool = True,
    **kwargs: Any,
) -> CapsulateEnvironment:
    """An environment for a task whose files are ``Dockerfile``, ``docker-compose.yaml`` and ``files``.

    The log folders are bound under ``root`` (the capsule is this machine), the way a trial binds /logs/agent and
    /logs/verifier in a real capsule."""
    env_dir = root / "environment"
    env_dir.mkdir(parents=True, exist_ok=True)
    if dockerfile is not None:
        (env_dir / "Dockerfile").write_text(dockerfile)
    if compose is not None:
        (env_dir / "docker-compose.yaml").write_text(compose)
    for name, text in (files or {}).items():
        (env_dir / name).parent.mkdir(parents=True, exist_ok=True)
        (env_dir / name).write_text(text)
    trial = TrialPaths(trial_dir=root / "trial")
    trial.mkdir()
    if log_mounts and "auto_mounts" not in kwargs:
        kwargs["auto_mounts"] = [
            {"type": "bind", "source": str(trial.agent_dir), "target": str(root / "logs" / "agent")},
            {"type": "bind", "source": str(trial.verifier_dir), "target": str(root / "logs" / "verifier")},
        ]
    return CapsulateEnvironment(
        environment_dir=env_dir,
        environment_name="hello",
        session_id=session_id,
        trial_paths=trial,
        task_env_config=config or EnvironmentConfig(cpus=1, memory_mb=1024),
        **kwargs,
    )


def docker_works() -> bool:
    """Whether this machine runs Docker (the stand-in capsule is this machine, so its Docker is the capsule's)."""
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def compose_down(project: str) -> None:
    """Remove a compose project's containers from this machine (a real capsule takes them along when destroyed)."""
    ids = subprocess.run(
        ["docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={project}"], capture_output=True, text=True, timeout=60
    ).stdout.split()
    if ids:
        subprocess.run(["docker", "rm", "-f", *ids], capture_output=True, timeout=120)
    subprocess.run(["docker", "network", "rm", f"{project}_default"], capture_output=True, timeout=60)
