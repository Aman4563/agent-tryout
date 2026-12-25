"""The workspace is measured while the agent works, and an agent that fills the disk is stopped.
The docker program is a script that plays the agent, the cleanup and the container that looks."""

from __future__ import annotations

import errno
import io
import os
import shutil
import threading
import time
from collections.abc import Callable
from itertools import count
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from tryout import config
from tryout.sandbox import disk
from tryout.sandbox.container import AgentSandbox, ExecResult

GIB = 1 << 30
SLEEPS = "exec sleep 60"
WRITES = f"head -c {4 << 20} /dev/zero; {SLEEPS}"  # with an end, whatever becomes of its parent
DOCKER = """#!/bin/sh
cd '{folder}' || exit 1
case "$*" in
    exec*) {{ {agent}; }} & echo $! > agent.pid; wait $!; exit $? ;;
    *--pid*) kill -KILL "$(cat agent.pid)" 2>/dev/null; echo stopped ;;
    "run --rm -i"*)
        echo "$*" | head -n 1 >> started
        while read -r line; do echo "$line" >> asked; {answer}; done
        echo ended >> started ;;
esac
"""


class Stage(NamedTuple):
    folder: Path
    play: Callable[..., ExecResult]

    def lines(self, name: str) -> list[str]:
        path = self.folder / name
        return path.read_text().splitlines() if path.exists() else []


@pytest.fixture
def stage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Stage:
    folder = tmp_path / "bin"
    folder.mkdir()
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(config, "CACHE", tmp_path)
    monkeypatch.setattr(config, "DISK_LOOK_S", 0.2)
    monkeypatch.setattr(disk, "_GLANCE_S", 0.05)

    def play(agent: str, answer: str, out: Any = None, timeout_s: int = 20) -> ExecResult:
        text = DOCKER.format(folder=folder, agent=agent, answer=answer)
        (folder / "docker").write_text(text)
        (folder / "docker").chmod(0o755)
        box = AgentSandbox(
            run_id="a", image="img", cli_path=None, cli_mount="", volume="vol", allow=frozenset(),
            egress_mode="enforce", egress="connect", env={}, secret_env={"TOKEN_ENV": "value"},
        )  # fmt: skip
        sink = io.BytesIO() if out is None else out
        return box.exec_agent(["agent"], sink, io.BytesIO(), None, timeout_s=timeout_s, grace_s=1)

    return Stage(folder, play)


@pytest.mark.parametrize(
    "measured", [f"{2 * GIB + 1} 300", "4096 200001"], ids=["too many bytes", "too many files"]
)
def test_an_agent_that_fills_the_disk_is_stopped(stage: Stage, measured: str) -> None:
    result = stage.play(SLEEPS, f"echo 90000000000 1000000 {measured}")
    assert result.capped == "workspace" and result.wall_s < 10
    assert not (result.timed_out or result.oom or result.unwritten), "its own doing, by one name"
    assert stage.lines("started")[-1] == "ended", "the container that looks ends with the run"


def test_an_honest_agent_is_left_alone(stage: Stage) -> None:
    result = stage.play("sleep 1", f"echo 90000000000 1000000 {2 * GIB} 200000")
    assert (result.exit_code, result.capped, result.unwritten) == (0, None, False)
    assert len(stage.lines("asked")) > 1
    assert len(stage.lines("started")) == 2, "one container answers all looks"


def test_the_container_that_looks_can_change_nothing(stage: Stage) -> None:
    stage.play("sleep 1", "echo 5 5 5 5")
    argv = stage.lines("started")[0].split(" -c ")[0]
    for words in ("--network none", "--read-only", "--cap-drop ALL", "--user 0:0",
                  "--cap-add DAC_READ_SEARCH", "--security-opt no-new-privileges",
                  "-v vol:/workspace:ro", "--log-driver none", "--label tryout.run=a"):  # fmt: skip
        assert words in argv, words
    assert argv.count("--cap-add") == argv.count("-v ") == 1 and "TOKEN_ENV" not in argv


def test_the_workspace_is_measured_only_if_its_disk_got_fuller(stage: Stage) -> None:
    """Counting every file is the dear part. It waits until the disk has taken so much more that
    the workspace may be over a cap."""
    stage.play("sleep 1", 'if [ "$line" = "0 0" ]; then echo 1000 50 600 7; else echo 1100 51; fi')
    first, *others = stage.lines("asked")
    assert first == "0 0", "whatever there is"
    assert others and set(others) == {f"{1000 + 2 * GIB - 600} {50 + 200_000 - 7}"}


@pytest.mark.parametrize("answer", ["sleep 30", "exit 1", "echo no", "echo 5", "echo 1 2 3"])
def test_a_look_without_an_answer_decides_nothing(
    stage: Stage, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    """And it doesn't hold up the time limit."""
    monkeypatch.setattr(disk, "_ANSWER_S", 0.5)
    monkeypatch.setattr(disk, "_END_S", 0.5)
    began = time.monotonic()
    result = stage.play(SLEEPS, answer, timeout_s=2)
    assert result.timed_out and result.capped is None and not result.unwritten
    assert result.wall_s < 4 and time.monotonic() - began < 8
    assert len(stage.lines("asked")) > 1, "the next look is a new try"


def test_a_disk_that_fills_quickly_is_looked_at_at_once(
    stage: Stage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A gigabyte in a second would be thirty between two looks. Docker's own disk is a file on
    the computer's, so its free space tells without a container."""
    monkeypatch.setattr(config, "DISK_LOOK_S", 600.0)
    began, real = time.monotonic(), shutil.disk_usage(stage.folder)

    def usage(path: object) -> Any:
        filled = 3 * GIB if time.monotonic() - began > 1 else 0
        return real._replace(free=100 * GIB - filled)

    monkeypatch.setattr(disk.shutil, "disk_usage", usage)
    then = f'[ "$line" = "0 0" ] && echo 5 5 5 5 || echo {3 * GIB} 9 {3 * GIB} 9'
    result = stage.play(SLEEPS, then)
    assert result.capped == "workspace" and result.wall_s < 10
    assert len(stage.lines("asked")) == 2


@pytest.mark.parametrize("left", [97, 99], ids=["filled", "as before"])
def test_a_disk_that_the_agent_fills_with_its_last_act_is_looked_at_too(
    stage: Stage, monkeypatch: pytest.MonkeyPatch, left: int
) -> None:
    """Or our own files would find no room, and that would be a fault of ours."""
    monkeypatch.setattr(disk, "_GLANCE_S", 60.0)  # the agent ends before the first one
    real, free = shutil.disk_usage(stage.folder), [100 * GIB]
    monkeypatch.setattr(
        disk.shutil, "disk_usage", lambda _: real._replace(free=free.pop() if free else left * GIB)
    )
    result = stage.play("exit 0", f"echo {3 * GIB} 9 {3 * GIB} 9")
    assert result.exit_code == 0 and result.capped == ("workspace" if left == 97 else None)
    assert stage.lines("asked") == (["0 0"] if left == 97 else [])


@pytest.mark.parametrize("error", [KeyboardInterrupt, OSError])
def test_the_watch_ends_however_its_run_does(
    stage: Stage, monkeypatch: pytest.MonkeyPatch, error: type[BaseException]
) -> None:
    """Left alone it would start a container every half minute for as long as this program runs,
    which can be days, and bring back the workspace of a run that is long gone."""

    def cleanup(box: AgentSandbox) -> bool:
        raise error("made up")

    monkeypatch.setattr(AgentSandbox, "kill_leftovers", cleanup)
    with pytest.raises(error):
        stage.play("sleep 0.5", "echo 5 5 5 5")
    assert "disk watch" not in {thread.name for thread in threading.enumerate()}
    assert stage.lines("started")[-1] == "ended"


class Full(io.RawIOBase):
    """A file on a disk that is full after a megabyte."""

    def __init__(self, code: int = errno.ENOSPC) -> None:
        self.size = 0
        self.code = code

    def writable(self) -> bool:
        return True

    def write(self, data: Any) -> int:
        if self.size >= 1 << 20:
            raise OSError(self.code, "No space left on device")
        taken = min(len(data), (1 << 20) - self.size)  # a part of it, as a real one does
        self.size += taken
        return taken


def test_an_output_that_cannot_be_saved_stops_the_agent_and_is_no_result(stage: Stage) -> None:
    """Its reader ended, nobody took the output any more, and the agent hung until its time was
    up. That read as its own result."""
    sink = Full()
    result = stage.play(WRITES, "echo 5 5 5 5", sink)
    assert result.unwritten and result.wall_s < 10
    assert not (result.timed_out or result.oom or result.capped)
    assert sink.size == 1 << 20, "a write that took only a part went on"


@pytest.mark.parametrize(
    ("code", "full"), [(errno.ENOSPC, True), (errno.EDQUOT, True), (errno.EIO, False)]
)
def test_it_says_whether_there_was_no_room_for_it(stage: Stage, code: int, full: bool) -> None:
    """Nobody can see on the disk that a quota is used up."""
    result = stage.play("head -c 1100000 /dev/zero", "echo 5 5 5 5", Full(code))
    assert (result.unwritten, result.disk_full) == (True, full)


@pytest.mark.parametrize(
    ("free", "full"), [(0, True), (4_999_999_999, True), (5_000_000_000, False), (None, False)]
)
def test_it_says_whether_the_disk_was_full_while_the_agent_worked(
    stage: Stage, monkeypatch: pytest.MonkeyPatch, free: int | None, full: bool
) -> None:
    """Its commands may have failed for that, though it ended as if all was well. For a moment is
    enough, and a disk that can't be looked at says nothing."""
    real, looks = shutil.disk_usage(stage.folder), count(1)

    def usage(path: object) -> Any:
        now = free if next(looks) == 3 else 100 * GIB
        if now is None:
            raise OSError(errno.EIO, "no answer")
        return real._replace(free=now)

    monkeypatch.setattr(disk.shutil, "disk_usage", usage)
    result = stage.play("sleep 1", "echo 5 5 5 5")
    assert next(looks) > 5
    # An agent that is at work then is ended, so 137 and not 0: it may hold a deleted file open,
    # which no count of the workspace finds, and go on to fill the computer's disk.
    assert (result.exit_code, result.unwritten, result.disk_full) == (
        137 if full else 0,
        False,
        full,
    )
    assert not (result.oom or result.timed_out or result.capped), "and nothing else is told"


def test_the_last_output_of_an_agent_counts_too(stage: Stage) -> None:
    result = stage.play("head -c 1100000 /dev/zero", "echo 5 5 5 5", Full())
    assert result.exit_code == 0 and result.unwritten


def test_an_agent_that_filled_the_disk_itself_is_not_our_fault(
    stage: Stage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Our write fails first. The last look is a whole one, and tells whose doing it was."""
    monkeypatch.setattr(config, "DISK_LOOK_S", 600.0)
    monkeypatch.setattr(disk, "_GLANCE_S", 600.0)
    result = stage.play(WRITES, f"echo 5 5 {3 * GIB} 9", Full())
    assert result.capped == "workspace" and not result.unwritten
    assert stage.lines("asked") == ["0 0"]


def test_ctrl_c_ends_the_container_that_looks_too(
    stage: Stage, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = time.sleep

    def sleep(seconds: float) -> None:
        if threading.current_thread() is threading.main_thread() and stage.lines("asked"):
            raise KeyboardInterrupt
        real(seconds)

    monkeypatch.setattr(time, "sleep", sleep)
    with pytest.raises(KeyboardInterrupt):
        stage.play(SLEEPS, "echo 5 5 5 5")
    assert stage.lines("started")[-1] == "ended"


def test_a_slow_docker_does_not_make_the_full_disk_wait(
    stage: Stage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The thread that looks at the workspace waits for its answer, for as long as half a minute."""
    began, real = time.monotonic(), shutil.disk_usage(stage.folder)

    def usage(path: object) -> Any:
        return real._replace(free=4 * GIB if time.monotonic() - began > 1 else 100 * GIB)

    monkeypatch.setattr(disk.shutil, "disk_usage", usage)
    monkeypatch.setattr(disk, "_END_S", 0.5)
    result = stage.play(SLEEPS, "sleep 30")
    assert result.disk_full and result.exit_code == 137
    assert result.wall_s < 5
