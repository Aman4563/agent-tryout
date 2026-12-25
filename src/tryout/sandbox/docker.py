"""Thin wrapper over the ``docker`` CLI.

Secrets never go on an argv: pass ``-e NAME`` in ``args`` and the value in ``env_extra``,
which is merged into the docker CLI's own environment only.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import subprocess
import tempfile
from pathlib import Path

from tryout import config

# The agent container's own user is PID 1's, not the agent's: every command run in that
# container for the agent, or reading what it left, starts with this.
EXEC_AS_AGENT = ["exec", "--user", "1000:1000"]
# For a container that looks at what an agent left: without a network, and a root that may read
# every file, no more.
READS_ALL = [
    "--network",
    "none",
    "--read-only",
    "--user",
    "0:0",
    "--cap-drop",
    "ALL",
    "--cap-add",
    "DAC_READ_SEARCH",
    "--security-opt",
    "no-new-privileges",
]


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
        start_new_session=capture,  # Ctrl-C in the terminal reaches this program alone
    )


def _label_args(labels: dict[str, str] | None) -> list[str]:
    args: list[str] = []
    for key, value in (labels or {}).items():
        args += ["--label", f"{key}={value}"]
    return args


def _lines(args: list[str]) -> list[str]:
    return [line for line in run(args).stdout.decode().splitlines() if line.strip()]


def rm_by_label(run_id: str) -> list[str]:
    """Remove every container, network and volume labelled ``tryout.run=<run_id>``. Returns
    what is still there afterwards ("volume NAME"), or what could not be listed. A step that
    fails or stalls does not stop the others and is not raised."""
    selector = f"label=tryout.run={run_id}"
    for listing, removal in (
        (["ps", "-aq"], ["rm", "-f"]),
        (["network", "ls", "-q"], ["network", "rm"]),
        (["volume", "ls", "-q"], ["volume", "rm", "-f"]),
    ):
        with contextlib.suppress(subprocess.SubprocessError, OSError):
            found = _lines([*listing, "--filter", selector])
            if found:
                run([*removal, *found], check=False)
    return by_label(run_id)


def by_label(run_id: str) -> list[str]:
    """The containers, networks and volumes labelled ``tryout.run=<run_id>`` ("volume NAME"),
    and what could not be listed."""
    selector = f"label=tryout.run={run_id}"
    found: list[str] = []
    for kind, listing in (
        ("container", ["ps", "-a", "--format", "{{.Names}}"]),
        ("network", ["network", "ls", "--format", "{{.Name}}"]),
        ("volume", ["volume", "ls", "--format", "{{.Name}}"]),
    ):
        try:
            found += [f"{kind} {name}" for name in _lines([*listing, "--filter", selector])]
        except (subprocess.SubprocessError, OSError) as exc:
            found.append(f"{kind}s that could not be listed ({type(exc).__name__})")
    return found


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


def script_image(name: str, script: Path, dockerfile: Path) -> str:
    """Build (or reuse) ``<name>:<sha12 of the script and the Dockerfile>``. The build sees the
    script and nothing else."""
    digest = hashlib.sha256(script.read_bytes() + b"\0" + dockerfile.read_bytes()).hexdigest()
    tag = f"{name}:{digest[:12]}"
    if image_exists(tag):
        return tag
    with tempfile.TemporaryDirectory() as context:
        (Path(context) / script.name).write_bytes(script.read_bytes())
        run(
            ["build", "-q", "-t", tag, "-f", str(dockerfile), context],
            timeout=config.BUILD_TIMEOUT_S,
        )
    return tag
