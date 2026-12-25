"""What a run needs of this computer, as it is at this moment."""

from __future__ import annotations

import contextlib
import os
import shutil
import socket
import subprocess
import sys
from collections.abc import Iterator

from tryout import config
from tryout.sandbox import docker, relay

_ANSWER_S = 20.0


def docker_answers() -> bool:
    try:
        docker.run(["version", "--format", "{{.Server.Version}}"], timeout=_ANSWER_S)
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def network_answers() -> bool:
    """Whether the model's service can be reached. That takes a connection and no request."""
    try:
        with socket.create_connection((relay.HOST, relay.PORT), timeout=_ANSWER_S):
            return True
    except OSError:
        return False


def disk_free_gb() -> float:
    config.CACHE.mkdir(parents=True, exist_ok=True)
    return shutil.disk_usage(config.CACHE).free / 1e9


def disk_is_full() -> bool:
    """Then whatever fails does so for this, and few errors say it: SQLite calls it "disk I/O
    error", and Docker shuts down."""
    try:
        return disk_free_gb() < 1
    except OSError:
        return False


def on_battery() -> bool | None:
    """None if this computer doesn't say."""
    try:
        said = subprocess.run(
            ["pmset", "-g", "batt"], capture_output=True, text=True, check=True, timeout=_ANSWER_S
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return "'Battery Power'" in said


@contextlib.contextmanager
def kept_awake() -> Iterator[subprocess.Popen[bytes] | None]:
    """Keep a Mac from falling asleep by itself for the block, or for as long as this program lives
    if it is killed. A closed lid and an empty battery are stronger."""
    process = None
    if sys.platform == "darwin":
        with contextlib.suppress(OSError):
            process = subprocess.Popen(
                ["caffeinate", "-i", "-w", str(os.getpid())],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )  # fmt: skip
    try:
        yield process
    finally:
        if process is not None:
            process.terminate()
            process.wait()


def notify(text: str) -> None:
    """A notice on the screen of a Mac. The text is an argument, so nothing in it is run."""
    if sys.platform != "darwin":
        return
    script = 'on run argv\ndisplay notification (item 1 of argv) with title "tryout"\nend run'
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(
            ["osascript", "-e", script, text], capture_output=True, check=False, timeout=_ANSWER_S
        )
