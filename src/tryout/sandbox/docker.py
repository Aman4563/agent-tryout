"""Thin wrapper over the ``docker`` CLI.

Secrets never go on an argv: pass ``-e NAME`` in ``args`` and the value in ``env_extra``,
which is merged into the docker CLI's own environment only.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import tempfile
from pathlib import Path

from tryout import config


def run(
    args: list[str],
    *,
    input: bytes | None = None,
    env_extra: dict[str, str] | None = None,
    timeout: float | None = None,
    check: bool = True,
    capture: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    """Run ``docker <args>``. ``capture=False`` lets an interactive container use the terminal.

    ``timeout`` defaults to ``config.DOCKER_TIMEOUT_S``; every call has one.
    """
    env = {**os.environ, **env_extra} if env_extra else None
    return subprocess.run(
        ["docker", *args],
        input=input,
        env=env,
        timeout=timeout if timeout is not None else config.DOCKER_TIMEOUT_S,
        check=check,
        capture_output=capture,
    )


def _label_args(labels: dict[str, str] | None) -> list[str]:
    args: list[str] = []
    for key, value in (labels or {}).items():
        args += ["--label", f"{key}={value}"]
    return args


def _lines(args: list[str]) -> list[str]:
    return [line for line in run(args).stdout.decode().splitlines() if line.strip()]


def rm_by_label(run_id: str) -> None:
    """Remove every container, network and volume labelled ``tryout.run=<run_id>``."""
    selector = f"label=tryout.run={run_id}"
    containers = _lines(["ps", "-aq", "--filter", selector])
    if containers:
        run(["rm", "-f", *containers], check=False)
    networks = _lines(["network", "ls", "-q", "--filter", selector])
    if networks:
        run(["network", "rm", *networks], check=False)
    volumes = _lines(["volume", "ls", "-q", "--filter", selector])
    if volumes:
        run(["volume", "rm", "-f", *volumes], check=False)


def network_create_internal(name: str, *, labels: dict[str, str] | None = None) -> None:
    # No IPv4 address on the host side of the bridge: on a Linux engine the network's
    # gateway address would otherwise reach host services (sshd, the docker API).
    opts = ["-o", "com.docker.network.bridge.inhibit_ipv4=true"]
    run(["network", "create", "--internal", *opts, *_label_args(labels), name])


def network_rm(name: str) -> None:
    run(["network", "rm", name], check=False)


def volume_create(name: str, *, labels: dict[str, str] | None = None) -> None:
    run(["volume", "create", *_label_args(labels), name])


def volume_rm(name: str) -> None:
    run(["volume", "rm", "-f", name], check=False)


def image_exists(tag: str) -> bool:
    return run(["image", "inspect", tag], check=False).returncode == 0


def build(
    dockerfile: Path,
    name: str,
    build_args: dict[str, str] | None = None,
    *,
    timeout: float | None = None,
) -> str:
    """Build ``dockerfile`` with an empty context as ``<name>:<sha12>``, or reuse that tag.

    The tag hashes the Dockerfile and the build arguments.
    """
    args = build_args or {}
    digest = hashlib.sha256(dockerfile.read_bytes())
    for key in sorted(args):
        digest.update(f"\0{key}={args[key]}".encode())
    tag = f"{name}:{digest.hexdigest()[:12]}"
    if image_exists(tag):
        return tag
    flags: list[str] = []
    for key, value in args.items():
        flags += ["--build-arg", f"{key}={value}"]
    with tempfile.TemporaryDirectory() as context:
        run(
            ["build", "-q", "-t", tag, "-f", str(dockerfile), *flags, context],
            timeout=timeout if timeout is not None else config.BUILD_TIMEOUT_S,
        )
    return tag
