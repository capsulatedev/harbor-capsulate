"""Capsulate for Harbor: `harbor run -e harbor_capsulate:CapsulateEnvironment` runs each trial in its own Capsulate
capsule, a cloud virtual machine, with the task's Docker environment inside it."""

from harbor_capsulate._version import __version__
from harbor_capsulate.environment import CapsulateEnvironment, CapsulateOptions, pick_size

__all__ = ["CapsulateEnvironment", "CapsulateOptions", "__version__", "pick_size"]
