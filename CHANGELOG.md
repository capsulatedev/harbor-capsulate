# Changelog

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
