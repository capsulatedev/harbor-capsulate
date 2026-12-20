# harbor-capsulate

Run [Harbor](https://github.com/harbor-framework/harbor) trials, such as Terminal-Bench 2.0, on
[Capsulate](https://capsulate.dev). Each trial gets its own Capsulate capsule: a KVM virtual machine with its own
kernel, not a container, started from a warm pool and destroyed when the trial ends. The task's own Docker
environment (its `Dockerfile`, `docker-compose.yaml` or prebuilt image) runs unchanged inside the capsule, the way
Harbor's other virtual machine providers run it.

```sh
pip install harbor-capsulate
```

Python 3.12 or later, Harbor 0.30, and the [`capsulate`](https://pypi.org/project/capsulate/) SDK (installed with
it). Harbor loads the environment by its import path; nothing else to configure.

This package is made by Capsulate, the company that runs the service it connects to.

## Get a Capsulate API key

Sign up at [capsulate.dev](https://capsulate.dev): Linux capsules need no invite and no card. Create a key with the
scopes `capsule:create`, `capsule:read`, `capsule:exec` and `capsule:destroy` (dashboard, Settings, API & Keys) and
put it in the environment:

```sh
export CAPSULATE_API_KEY=...
```

## Run trials on Capsulate

Pass the environment's import path to `--env` (`-e`):

```sh
# Harbor's oracle agent on the first Terminal-Bench 2.0 task: checks the setup without a model
harbor run -d terminal-bench@2.0 -l 1 -a oracle -e harbor_capsulate:CapsulateEnvironment -n 1

# a real agent
export ANTHROPIC_API_KEY=...
harbor run -d terminal-bench@2.0 -a claude-code -m anthropic/claude-sonnet-5-5 \
  -e harbor_capsulate:CapsulateEnvironment -n 4
```

`-n` is how many trials run at once: each one is a capsule, so keep it within your team's capsule limit (one on
Free). A capsule over the limit is refused with a clear error, never left waiting.

Options go through `--ek` (`--environment-kwarg`):

```sh
harbor run ... -e harbor_capsulate:CapsulateEnvironment --ek size=4c8g --ek region=hel1
```

| Option | Default | Meaning |
|---|---|---|
| `template` | `CAPSULATE_TEMPLATE`, else `ubuntu-22.04-headless` | Linux template each capsule starts from (Docker is in Capsulate's Linux images from 2.5.0 on) |
| `size` | `CAPSULATE_SIZE`, else the smallest that fits the task | `1c2g`, `2c4g` or `4c8g`, picked from the task's `cpus` and `memory_mb` |
| `region` | `CAPSULATE_REGION`, else any | Region id, such as `hel1` or `fsn1` |
| `base_url` | `CAPSULATE_BASE_URL`, else `https://api.capsulate.dev` | The Capsulate API |
| `compose_up_timeout_sec` | `600` | How long `docker compose up` may take |
| `keep_on_failure` | `false` | Keep a capsule whose start failed, to look at it (destroy it in the dashboard after) |

A task that asks for more than 4 CPUs or 8 GiB is refused before any capsule starts; lower it with Harbor's
`--override-cpus` and `--override-memory-mb`.

## How a trial runs

1. A capsule of the right size starts. Harbor's compose files (build or prebuilt image, resources, log mounts, the
   task's `[environment.env]`, no network), the task's `environment/` folder and any `--extra-docker-compose` files
   are copied into it.
2. The task image is built or pulled inside the capsule (Docker Hub pulls go through `mirror.gcr.io`), and
   `docker compose up` starts the main service and any sidecars.
3. The agent's and verifier's commands run in the main service with `docker compose exec`. A command may run for as
   long as the trial allows; on its timeout the image's own `timeout` stops it inside the container, and Harbor gets
   exit code 124, as with its other providers.
4. Files move through the Capsulate files API. Harbor's `/logs/agent` and `/logs/verifier` are bound to the same
   paths in the capsule, so logs and the reward are read from there directly.
5. When the trial ends the capsule is destroyed, with everything in it. If Harbor cancels a trial while its capsule
   is still being created (its build timeout, or Ctrl-C), the capsule is destroyed as soon as it arrives.

Environment values (the task's `[environment.env]`, `--ae` agent variables, model API keys Harbor passes to agents)
never travel in a command line: they are written to a file only root can read inside the capsule, and read from there
by the shell that starts `docker compose`. So they do not appear in the capsule's command history in the dashboard.

Tasks whose network mode is `no-network` (`network_mode = "no-network"` in `[environment]`, or the older
`allow_internet = false`) run with no network in the main service, as on Harbor's Docker provider. The capsule
itself keeps its network so it can pull images.

Not supported in 0.1.0: GPUs and TPUs, SSH into the trial (`--ssh`), network allowlists, Windows tasks and
`auto_mounting`. Harbor refuses such a task before it starts.

## Limits

| Limit | Value |
|---|---|
| A trial's capsule lifetime | your plan's capsule lifetime (60 minutes on Free); a trial that outlives it ends with an error that says so |
| Command output | 64 MiB per stream; past it the last bytes are kept |
| Capsule sizes | `1c2g`, `2c4g`, `4c8g` (a size your plan does not include is refused) |

## On Windows

Task scripts need Unix line endings. Git for Windows with `core.autocrlf=true` (its installer's default) checks out
the scripts of a dataset Harbor clones with CRLF endings, and they then fail with exit 127 ("cannot execute: required
file not found"). Harbor's Docker environment fails the same way. Turn autocrlf off for Harbor's own clones in the
shell that runs it, and remove the dataset copy Harbor already cached, so it is cloned again:

```powershell
$env:GIT_CONFIG_COUNT = "1"; $env:GIT_CONFIG_KEY_0 = "core.autocrlf"; $env:GIT_CONFIG_VALUE_0 = "false"
```

## What it sends and stores

- To the Capsulate API only (`api.capsulate.dev`, or `base_url`), with your key: launches, the task's environment
  folder and test files, the agent's and verifier's commands and files, and destroys. The key is read from
  `CAPSULATE_API_KEY` and never written anywhere.
- On your machine: nothing beyond Harbor's own trial folders.

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md). Issues: https://github.com/capsulatedev/harbor-capsulate/issues.
Licensed under MIT.
