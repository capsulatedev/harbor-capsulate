"""A whole Harbor trial on the Capsulate environment: Harbor's oracle agent solves a task, Harbor's verifier scores it.

The stand-in capsule is this machine, so Harbor's log folders are bound at /logs/agent and /logs/verifier here, as they
are in a real capsule: the test runs only where /logs can be written (CI makes it with sudo) and Docker works."""

from __future__ import annotations

import asyncio
import os
import shutil
from collections.abc import Iterator
from pathlib import Path

import fake_api
import pytest
from conftest import IMAGE, compose_down, docker_works
from harbor.models.trial.config import AgentConfig, EnvironmentConfig, TaskConfig, TrialConfig
from harbor.models.trial.result import TrialResult
from harbor.trial.trial import Trial

LOGS = Path("/logs")


def _logs_writable() -> bool:
    try:
        LOGS.mkdir(exist_ok=True)
    except OSError:
        return False
    return os.access(LOGS, os.W_OK)


pytestmark = [
    pytest.mark.skipif(not docker_works(), reason="needs Docker on this machine"),
    pytest.mark.skipif(not _logs_writable(), reason="needs a writable /logs (sudo mkdir -m 1777 /logs)"),
]


@pytest.fixture
def clean_logs() -> Iterator[None]:
    """Leave /logs as it was: the trial's bound folders are removed afterwards when the test made them."""
    made = [p for p in (LOGS / "agent", LOGS / "verifier", LOGS / "artifacts") if not p.exists()]
    yield
    for p in made:
        shutil.rmtree(p, ignore_errors=True)


def _task(root: Path, *, answer: str = "42") -> Path:
    task = root / "task"
    for directory in ("environment", "solution", "tests"):
        (task / directory).mkdir(parents=True)
    (task / "environment" / "Dockerfile").write_text(f"FROM {IMAGE}\nWORKDIR /app\n")
    (task / "instruction.md").write_text("Write 42 to /app/answer.txt.\n")
    (task / "solution" / "solve.sh").write_text(f"#!/bin/bash\nset -eu\necho {answer} > /app/answer.txt\necho solved\n")
    (task / "tests" / "test.sh").write_text(
        "#!/bin/bash\n"
        'if [ "$(cat /app/answer.txt)" = 42 ]; then echo 1 > /logs/verifier/reward.txt; else echo 0 > /logs/verifier/reward.txt; fi\n'
    )
    (task / "task.toml").write_text(
        '[task]\nname = "capsulate/answer"\n'
        "[agent]\ntimeout_sec = 120\n"
        "[verifier]\ntimeout_sec = 120\n"
        "[environment]\nbuild_timeout_sec = 600\ncpus = 1\nmemory_mb = 1024\n"
    )
    return task


async def _run(root: Path, answer: str) -> tuple[Trial, TrialResult]:
    async with asyncio.timeout(900):
        trial = await Trial.create(
            TrialConfig(
                task=TaskConfig(path=_task(root, answer=answer)),
                trial_name="capsulate-oracle",
                trials_dir=root / "trials",
                agent=AgentConfig(name="oracle"),
                environment=EnvironmentConfig(import_path="harbor_capsulate:CapsulateEnvironment", delete=True),
            )
        )
        try:
            return trial, await trial.run()
        finally:
            compose_down("capsulate-oracle__env".lower())


@pytest.mark.usefixtures("clean_logs")
@pytest.mark.parametrize(("answer", "reward"), [("42", 1), ("41", 0)])
async def test_an_oracle_trial_scores_a_reward(tmp_path: Path, api: fake_api.FakeApi, answer: str, reward: int) -> None:
    trial, result = await _run(tmp_path, answer)
    assert result.exception_info is None, result.exception_info
    assert result.verifier_result is not None and result.verifier_result.rewards == {"reward": reward}
    assert [p for m, p, _ in api.calls if m == "POST" and p == "/sessions"] == ["/sessions"]
    assert [p for m, p, _ in api.calls if m == "DELETE"] == ["/sessions/sess-fake-1"]
    oracle_log = trial.paths.agent_dir / "oracle.txt"
    assert "solved" in oracle_log.read_text()
