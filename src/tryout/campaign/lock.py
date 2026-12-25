"""One runner at a time on this computer: all campaigns share its Docker and its allowance.

The runner holds a lock on a file, which the system gives up when it dies, however that is. What
the file says is only who holds it. It is written over in its place and always as long, since that
works on a full disk too."""

from __future__ import annotations

import fcntl
import json
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from tryout import config
from tryout.campaign import clock
from tryout.campaign.machine import WithRoom, at_once
from tryout.campaign.setup import Refused
from tryout.schema import Strict

_PATIENCE_S = 2.0  # somebody may only be looking who holds it
_SIZE = 4096


class Holder(Strict):
    pid: int
    campaign: str
    since: datetime


def _path() -> Path:
    return config.CACHE / "runner.lock"


@contextmanager
def alone(campaign: str, with_room: WithRoom = at_once) -> Iterator[None]:
    """Be the one runner for the block, or Refused. The file comes before all else, so on a full
    disk ``with_room`` waits until it can be made."""
    file = with_room(_open)
    try:
        give_up = time.monotonic() + _PATIENCE_S
        while not _taken(file, fcntl.LOCK_EX):
            if time.monotonic() > give_up:
                raise Refused(_busy(holder()))
            time.sleep(0.1)
        me = Holder(pid=os.getpid(), campaign=campaign, since=clock.now())
        with_room(lambda: os.pwrite(file, me.model_dump_json().encode().ljust(_SIZE), 0))
        yield
    finally:
        os.close(file)


def _open() -> int:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    return os.open(path, os.O_RDWR | os.O_CREAT, 0o600)


def _taken(opened: int, how: int) -> bool:
    try:
        fcntl.flock(opened, how | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def holder() -> Holder | None:
    """Who is at work now, or None."""
    try:
        with open(_path(), encoding="utf-8") as file:
            if _taken(file.fileno(), fcntl.LOCK_SH):
                return None
            return Holder.model_validate(json.loads(file.read()), strict=False)
    except (OSError, ValueError):
        return None


def _busy(who: Holder | None) -> str:
    if who is None:
        return "Another runner is starting on this computer. Only one can be at work at a time."
    return (
        f"Another runner is at work on this computer: campaign {who.campaign}, process {who.pid}, "
        f"since {who.since.astimezone():%H:%M on %-d %B}. Only one can be at work at a time, as "
        "all share the day's allowance. Watch it with `uv run tryout status "
        f"{who.campaign}`, or stop it with Ctrl-C where it runs."
    )
