"""A run that is stopped from outside: its terminal is closed, or it is told to end. The command
runs as a program of its own in a terminal of its own, with a stand-in for docker."""

from __future__ import annotations

import os
import select
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.unit.tokens import FAKE_CF_ACCOUNT, fake_cf_token
from tryout import config

# The command as it is typed, with what a test must not use replaced: the Keychain, downloads and
# the building of images.
COMMAND = f"""
import signal, sys
from pathlib import Path
from tryout import cli, spike
from tryout.agents import pins
from tryout.sandbox import toy
from tryout.secrets import cloudflare
for each in (signal.SIGHUP, signal.SIGTERM):
    signal.signal(each, signal.SIG_DFL)  # whatever the test itself was started with
signal.signal(signal.SIGINT, signal.default_int_handler)
cloudflare.load = lambda: cloudflare.Credential({FAKE_CF_ACCOUNT!r}, {fake_cf_token()!r})
pins.fetch = lambda name: Path(__file__)
toy.toy_image, toy.toy_mirror = lambda: "toy:x", lambda: "0" * 40
spike.populate = lambda *args: None
cli.app(["spike", "opencode", "--prompt", "trivial", "--egress", "enforce"])
"""


@dataclass
class Running:
    process: subprocess.Popen[bytes]
    terminal: int  # our end of its terminal
    state: Path  # of the stand-in docker
    cache: Path

    def __post_init__(self) -> None:
        # What it writes is read, or it could not end: a terminal holds only so much.
        self.said = b""
        self._closing = threading.Event()
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        while not self._closing.is_set():
            if select.select([self.terminal], [], [], 0.05)[0]:
                try:
                    self.said += os.read(self.terminal, 4096)
                except OSError:  # nobody has the other end open any more
                    return

    def wait_for(self, what: Callable[[], object]) -> None:
        deadline = time.monotonic() + 30
        while not what():
            assert self.process.poll() is None, f"it ended early: {self.said!r}"
            assert time.monotonic() < deadline, self.said
            time.sleep(0.02)

    def close_terminal(self) -> None:
        if self.terminal >= 0:
            self._closing.set()
            self._reader.join()
            os.close(self.terminal)
            self.terminal = -1

    def made(self) -> list[str]:
        return sorted(path.name for path in self.state.glob("* *"))

    def agent_is_there(self) -> bool:
        try:
            os.kill(int((self.state / "agent.pid").read_text()), 0)
        except ProcessLookupError:
            return False
        return True


Start = Callable[[], Running]


@pytest.fixture
def start(tmp_path: Path) -> Iterator[Start]:
    state, cache, bin_ = tmp_path / "state", tmp_path / "cache", tmp_path / "bin"
    state.mkdir()
    bin_.mkdir()
    stand_in = Path(__file__).with_name("stand_in_docker.py")
    for name, line in (
        ("docker", f'exec "{sys.executable}" -S "{stand_in}" "$@"'),
        ("gitleaks", ""),
    ):
        (bin_ / name).write_text(f"#!/bin/sh\n{line}\n")
        (bin_ / name).chmod(0o755)
    (tmp_path / "command.py").write_text(COMMAND)
    env = {
        **os.environ,
        "PATH": f"{bin_}{os.pathsep}{os.environ['PATH']}",
        "TRYOUT_CACHE": str(cache),
        "STAND_IN_STATE": str(state),
        "STAND_IN_RM_S": "0.5",
    }
    started: list[Running] = []

    def begin() -> Running:
        ours, theirs = os.openpty()
        process = subprocess.Popen(
            [sys.executable, str(tmp_path / "command.py")],
            cwd=config.REPO_ROOT,
            env=env,
            preexec_fn=lambda: os.login_tty(theirs),
            pass_fds=[theirs],
        )
        os.close(theirs)
        started.append(Running(process, ours, state, cache))
        return started[-1]

    try:
        yield begin
    finally:
        for made in started:
            if made.process.poll() is None:
                made.process.kill()
                made.process.wait(timeout=10)
            made.close_terminal()
        if (state / "agent.pid").exists() and started[-1].agent_is_there():
            os.kill(int((state / "agent.pid").read_text()), signal.SIGKILL)


@pytest.fixture
def running(start: Start) -> Running:
    """A run whose agent is at work."""
    made = start()
    made.wait_for((made.state / "agent.pid").exists)
    assert [name.split()[0] for name in made.made()] == [
        "container", "container", "container", "network", "volume",
    ]  # fmt: skip
    return made


def nothing_is_left(run: Running) -> None:
    run.process.wait(timeout=30)
    assert run.made() == []
    assert not run.agent_is_there()
    assert list((run.cache / "staging").iterdir()) == [], "no unredacted output"
    # Docker may still be creating what it was asked for, so the next start looks once more.
    assert len(list((run.cache / "runs").glob("*.lock"))) == 1
    # What the run used is not known, so its booking stands, as after Ctrl-C.
    assert '"end": null' in (run.cache / "allowance.json").read_text()


def test_closing_the_terminal_removes_everything(running: Running) -> None:
    running.close_terminal()
    nothing_is_left(running)


@pytest.mark.parametrize("how", [signal.SIGTERM, signal.SIGHUP, signal.SIGINT], ids=str)
def test_being_told_to_end_removes_everything(running: Running, how: signal.Signals) -> None:
    running.process.send_signal(how)
    nothing_is_left(running)


@pytest.mark.parametrize("again", [signal.SIGTERM, signal.SIGHUP, signal.SIGINT], ids=str)
def test_a_second_signal_does_not_cut_the_removal_short(
    running: Running, again: signal.Signals
) -> None:
    running.process.send_signal(signal.SIGTERM)
    running.wait_for((running.state / "removing").exists)
    running.process.send_signal(again)
    nothing_is_left(running)


def test_ctrl_c_typed_again_does_not_cut_the_removal_short(running: Running) -> None:
    """A typed Ctrl-C reaches every program in the terminal, the docker clients that remove
    things included."""
    os.write(running.terminal, b"\x03")
    running.wait_for((running.state / "removing").exists)
    deadline = time.monotonic() + 30
    while running.process.poll() is None and time.monotonic() < deadline:
        os.write(running.terminal, b"\x03")  # again and again, as long as it takes
        time.sleep(0.1)
    nothing_is_left(running)


def test_what_docker_made_after_a_run_was_stopped_goes_at_the_next_start(
    start: Start, running: Running
) -> None:
    running.process.send_signal(signal.SIGTERM)
    nothing_is_left(running)
    (lock,) = (running.cache / "runs").glob("*.lock")
    late = running.state / f"container relay-{lock.stem}"
    late.write_text(lock.stem)  # the daemon finishes what its client no longer waits for
    (running.state / "agent.pid").unlink()

    second = start()
    second.wait_for((second.state / "agent.pid").exists)
    second.wait_for(lambda: b"did not end, left behind" in second.said)
    assert not late.exists() and not lock.exists()
    second.process.send_signal(signal.SIGINT)
    second.process.wait(timeout=30)


def test_a_second_start_leaves_a_run_that_is_going_on_alone(start: Start, running: Running) -> None:
    first = running.made()
    (running.state / "agent.pid").unlink()

    second = start()
    second.wait_for((second.state / "agent.pid").exists)  # its own agent
    assert set(first) <= set(second.made())
    assert len(list((second.cache / "staging").iterdir())) == 2
    for run in (second, running):
        run.process.send_signal(signal.SIGINT)
        run.process.wait(timeout=30)
    assert running.made() == []


def test_the_next_start_removes_what_a_killed_run_left(start: Start, running: Running) -> None:
    left = running.made()
    running.process.kill()
    running.process.wait(timeout=10)
    os.kill(int((running.state / "agent.pid").read_text()), signal.SIGKILL)
    (running.state / "agent.pid").unlink()
    assert running.made() == left, "a killed program cleans up nothing"

    second = start()
    second.wait_for((second.state / "agent.pid").exists)
    assert not set(second.made()) & set(left)
    assert len(list((second.cache / "staging").iterdir())) == 1, "only its own"
    second.wait_for(lambda: b"did not end, left behind" in second.said)
    second.process.send_signal(signal.SIGINT)
    second.process.wait(timeout=30)
    assert second.made() == []
