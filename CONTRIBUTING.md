# Contributing to harbor-capsulate

This repository is published from Capsulate's main repository, where the package is developed and tested with the
Capsulate API it calls. Issues and pull requests here are welcome: a maintainer applies an accepted change there and
it comes back here with the next sync, credited to you.

## Set up a checkout

```sh
python3.12 -m venv .venv
. .venv/bin/activate
pip install -e '.[test]'
```

The Docker tests need Docker running on your machine (they skip without it). The trial test also needs a `/logs`
folder you can write to, because it binds Harbor's log folders there as a real capsule does:

```sh
sudo mkdir -m 1777 -p /logs
```

## Change the package

- `harbor_capsulate/environment.py` is the environment: its options, the capsule's lifecycle (`start`, `stop`), the
  compose files staged in the capsule, `exec` in a compose service, and files both ways.
- `harbor_capsulate/_shell.py` runs commands as jobs inside a capsule: one exec call starts a job and waits up to 60
  seconds for it, longer jobs are checked on in further calls, a timeout stops the whole process group, and a call the
  network dropped is checked before anything runs again, so a command never runs twice. Large commands, stdin, output
  and files go through the files API in parts.
- `harbor_capsulate/_docker.py` waits for the capsule's Docker daemon.
- `tests/fake_api.py` is a stand-in for the Capsulate API that runs each exec on this machine; with Docker running
  here, that machine's Docker stands in for the capsule's.

Capsulate keeps one copy of `_shell.py`, `_docker.py` and `fake_api.py` for all its Python integrations; change them
there.

## Run checks

```sh
ruff check . && ruff format --check .
mypy
pytest
```

| Test | What it proves |
|---|---|
| `tests/test_environment.py` | options and their environment defaults, sizes, the API key, a refused launch, a template without Docker, `keep_on_failure`, a start cancelled while its capsule is being created, an ended capsule |
| `tests/test_docker.py` | commands in the main service (user, working folder, startup environment), environment values kept out of command lines, timeouts, files both ways, log folders read directly, sidecars, no network, a prebuilt image, a failed build (needs Docker) |
| `tests/test_trial.py` | a whole Harbor trial: the oracle agent solves a task and Harbor's verifier scores it 1, and 0 for a wrong answer (needs Docker and `/logs`) |
| `tests/test_live.py` (live) | the environment and an oracle trial to a reward on Capsulate itself |

## Live check

Launches small Linux capsules one at a time for about fifteen minutes (a few credits) and removes them. Use a
development team's key:

```sh
CAPSULATE_LIVE=1 CAPSULATE_API_KEY=... pytest -m live -v
```

Then one Terminal-Bench 2.0 trial through Harbor itself:

```sh
harbor run -d terminal-bench@2.0 -l 1 -a oracle -e harbor_capsulate:CapsulateEnvironment -n 1
```

Optional: `CAPSULATE_TEMPLATE`, `CAPSULATE_SIZE` and `CAPSULATE_BASE_URL`. Nothing prints the key.

## Release

Set the new version in `harbor_capsulate/_version.py`, add its section to `CHANGELOG.md`, and tag the commit on
`main` as `v<version>`. The release workflow runs the tests, builds the package and publishes it to PyPI through
trusted publishing.
