"""Thin wrapper over the ``docker`` CLI.

Secrets never go on an argv: pass ``-e NAME`` in ``args`` and the value in ``env_extra``,
which is merged into the docker CLI's own environment only.
"""

from __future__ import annotations

import os
import subprocess


def run(
    args: list[str],
    *,
    input: bytes | None = None,
    env_extra: dict[str, str] | None = None,
    timeout: float | None = None,
    check: bool = True,
    capture: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    """Run ``docker <args>``. ``capture=False`` lets an interactive container use the terminal."""
    env = {**os.environ, **env_extra} if env_extra else None
    return subprocess.run(
        ["docker", *args],
        input=input,
        env=env,
        timeout=timeout,
        check=check,
        capture_output=capture,
    )
