"""Against Capsulate itself: needs CAPSULATE_LIVE=1 and CAPSULATE_API_KEY (each test launches a capsule and spends a few
credits; every capsule is destroyed at the end). CAPSULATE_TEMPLATE and CAPSULATE_SIZE pick the capsule."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest
from conftest import make_env, skip_unless_live
from harbor.models.trial.config import AgentConfig, EnvironmentConfig, TaskConfig, TrialConfig
from harbor.trial.trial import Trial

pytestmark = [pytest.mark.live, skip_unless_live]

LIVE_DOCKERFILE = "FROM ubuntu:24.04\nWORKDIR /app\n"


async def test_live_environment(tmp_path: Path) -> None:
    async with asyncio.timeout(1200):
        env = make_env(tmp_path, dockerfile=LIVE_DOCKERFILE, log_mounts=False)
        try:
            await env.start(force_build=False)
            res = await env.exec("echo hi; pwd; id -un", env={"TOKEN": "live-value"})
            assert (res.return_code, res.stdout) == (0, "hi\n/app\nroot\n")
            assert (await env.exec('printf %s "$TOKEN"', env={"TOKEN": "live-value"})).stdout == "live-value"
            t0 = time.monotonic()
            res = await env.exec("sleep 600", timeout_sec=5)
            assert res.return_code == 124 and time.monotonic() - t0 < 120
            src = tmp_path / "src"
            (src / "sub").mkdir(parents=True)
            (src / "sub" / "f.txt").write_text("payload", newline="\n")
            await env.upload_dir(src, "/app/in")
            await env.download_dir("/app/in", tmp_path / "back")
            assert (tmp_path / "back" / "sub" / "f.txt").read_text() == "payload"
        finally:
            await env.stop(delete=True)


async def test_live_oracle_trial(tmp_path: Path) -> None:
    task = tmp_path / "task"
    for directory in ("environment", "solution", "tests"):
        (task / directory).mkdir(parents=True)
    (task / "environment" / "Dockerfile").write_text(LIVE_DOCKERFILE, newline="\n")
    (task / "instruction.md").write_text("Write 42 to /app/answer.txt.\n", newline="\n")
    (task / "solution" / "solve.sh").write_text("#!/bin/bash\nset -eu\necho 42 > /app/answer.txt\n", newline="\n")
    (task / "tests" / "test.sh").write_text(
        '#!/bin/bash\nif [ "$(cat /app/answer.txt)" = 42 ]; then echo 1 > /logs/verifier/reward.txt; '
        "else echo 0 > /logs/verifier/reward.txt; fi\n",
        newline="\n",
    )
    (task / "task.toml").write_text(
        '[task]\nname = "capsulate/answer"\n[agent]\ntimeout_sec = 300\n[verifier]\ntimeout_sec = 300\n'
        "[environment]\nbuild_timeout_sec = 900\ncpus = 1\nmemory_mb = 2048\n",
        newline="\n",
    )
    async with asyncio.timeout(1800):
        trial = await Trial.create(
            TrialConfig(
                task=TaskConfig(path=task),
                trial_name="capsulate-live-oracle",
                trials_dir=tmp_path / "trials",
                agent=AgentConfig(name="oracle"),
                environment=EnvironmentConfig(import_path="harbor_capsulate:CapsulateEnvironment", delete=True),
            )
        )
        result = await trial.run()
    assert result.exception_info is None, result.exception_info
    assert result.verifier_result is not None and result.verifier_result.rewards == {"reward": 1}
