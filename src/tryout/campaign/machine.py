"""What a run needs of this computer, as it is at this moment."""

from __future__ import annotations

import contextlib
import errno
import math
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from typing import Protocol

from tryout import config
from tryout.campaign import clock
from tryout.sandbox import docker, relay

_ANSWER_S = 20.0
_LOOK_S = 1.0
FULL_GB = 1.0  # with less, whatever fails is taken to fail for want of room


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
    there = config.CACHE  # or where it will be: a full disk takes no new folder
    while not there.exists():
        there = there.parent
    return shutil.disk_usage(there).free / 1e9


_last_full = -math.inf  # when the disk was last seen full, by ``clock.awake``


def disk_is_full() -> bool:
    global _last_full
    try:
        full = disk_free_gb() < FULL_GB
    except OSError:
        return False
    if full:
        _last_full = clock.awake()
    return full


def disk_was_full(since: float) -> bool:
    """Whether it was full at any time since then, by ``clock.awake``."""
    return disk_is_full() or _last_full >= since


@contextlib.contextmanager
def disk_watched() -> Iterator[None]:
    """Look at the disk every second for the block, which costs nothing. By the time that somebody
    asks why something failed, there may be room again."""
    over = threading.Event()

    def look() -> None:
        while not over.wait(_LOOK_S):
            disk_is_full()

    thread = threading.Thread(target=look, name="room on the disk", daemon=True)
    thread.start()
    try:
        yield
    finally:
        over.set()
        thread.join()


def for_want_of_room(error: BaseException) -> bool:
    """Whether this went wrong as the disk is full. Few errors say so: SQLite may call it "disk I/O
    error", and Docker shuts down. And of a quota that is used up only the error tells, or the one
    behind it."""
    behind: BaseException | None = error
    while behind is not None:
        if isinstance(behind, OSError) and behind.errno in (errno.ENOSPC, errno.EDQUOT):
            return True
        if getattr(behind, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL:
            return True
        behind = behind.__cause__ or behind.__context__
    return disk_is_full()


class WithRoom(Protocol):
    """Does something, and does it again for as long as it fails for want of room."""

    def __call__[T](self, do: Callable[[], T], /) -> T: ...


def at_once[T](do: Callable[[], T], /) -> T:
    """Nobody waits: it works, or its error is raised."""
    return do()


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
