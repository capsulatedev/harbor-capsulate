# Changelog

## 0.1.1

- A command never runs twice. When the network dropped the answer of a command that had already ended, the retry
  started it again (the finished job's folder was gone, so the job looked never started). A finished job now leaves a
  small tombstone in the capsule (its exit code, removed after a day), and a start that reaches a job already there
  only reports on it. A command whose answer was lost fails with an error giving its exit code instead of running
  again.

## 0.1.0

First release, for Harbor 0.30.

- `harbor_capsulate:CapsulateEnvironment`: each trial runs in its own Capsulate capsule, a KVM virtual machine,
  created when the trial starts and destroyed when it ends, also when Harbor cancels the trial mid-start.
- The task's Docker environment runs inside the capsule on Harbor's own compose files (build or prebuilt image,
  resources, log mounts, startup environment, no network), with sidecar services, as on Harbor's other virtual machine
  providers.
- Commands run as jobs inside the capsule, so they may run as long as the trial allows; a timeout stops the command
  inside the container and answers exit code 124.
- Environment values reach `docker compose` through a root-only file in the capsule, never a command line.
- The capsule size follows the task's `cpus` and `memory_mb`; options through `--ek`.
- Licensed under MIT.
