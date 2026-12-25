"""Only one runner is at work at a time, and one that dies leaves the place free."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from tryout import config
from tryout.campaign import lock
from tryout.campaign.lock import alone, holder
from tryout.campaign.setup import Refused

HOLDS = """
import sys, time
from tryout.campaign.lock import alone
with alone("the-first"):
    print("held", flush=True)
    time.sleep(60)
"""


@pytest.fixture
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(config, "CACHE", tmp_path)
    monkeypatch.setattr(lock, "_PATIENCE_S", 0.2)
    return tmp_path


def test_a_second_runner_is_refused_and_told_of_the_first(cache: Path) -> None:
    env = {**os.environ, "TRYOUT_CACHE": str(cache)}
    first = subprocess.Popen([sys.executable, "-c", HOLDS], stdout=subprocess.PIPE, env=env)
    try:
        assert first.stdout is not None and first.stdout.readline() == b"held\n"
        with pytest.raises(Refused) as refused, alone("the-second"):
            pass
        assert "campaign the-first" in str(refused.value)
        assert f"process {first.pid}" in str(refused.value)
        who = holder()
        assert who is not None and (who.campaign, who.pid) == ("the-first", first.pid)
        # Killed, it gives the place up without having cleaned anything.
        first.send_signal(signal.SIGKILL)
        first.wait(timeout=10)
        assert holder() is None
        with alone("the-second"):
            now = holder()
            assert now is not None and now.campaign == "the-second"
        assert holder() is None
    finally:
        first.kill()
        first.wait(timeout=10)


def test_nobody_is_at_work_where_nothing_ever_ran(cache: Path) -> None:
    assert holder() is None and not list(cache.iterdir())


def test_a_look_at_the_lock_does_not_turn_a_runner_away(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fcntl
    import threading
    import time

    monkeypatch.setattr(lock, "_PATIENCE_S", 5.0)
    (cache / "runner.lock").touch()
    with open(cache / "runner.lock") as looking:
        fcntl.flock(looking, fcntl.LOCK_SH)
        threading.Timer(0.3, lambda: fcntl.flock(looking, fcntl.LOCK_UN)).start()
        began = time.monotonic()
        with alone("a-campaign"):
            assert time.monotonic() - began >= 0.2


def test_the_holder_is_written_over_in_its_place(cache: Path) -> None:
    """On a disk without a free byte nothing else gets into the file."""
    names = ("a-campaign-with-quite-a-long-name", "short", "another")
    with alone(names[0]):
        size, there = (cache / "runner.lock").stat().st_size, (cache / "runner.lock").stat().st_ino
    for name in names:
        with alone(name):
            now = holder()
            assert now is not None and (now.campaign, now.pid) == (name, os.getpid())
        after = (cache / "runner.lock").stat()
        assert (after.st_size, after.st_ino) == (size, there)
