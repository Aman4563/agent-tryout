"""The commands as a person types them: what they print, and how they end."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner, Result

from tests.unit import campaign_world as world
from tests.unit.campaign_world import ALL, Scene, recorded
from tryout import cli, config
from tryout.campaign import doctor, loop
from tryout.campaign.doctor import Check
from tryout.cli import app
from tryout.sandbox import docker, leftovers


@pytest.fixture
def scene(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Scene:
    found = Scene(tmp_path / "root", tmp_path / "cache", monkeypatch.setattr)
    monkeypatch.setattr(docker, "by_label", lambda run_id: [])
    monkeypatch.setattr(docker, "rm_by_label", lambda run_id: [])
    world.build(tmp_path / "root", world.HOSTED_CONFIG, samples=1)
    return found


def tryout(*args: str) -> Result:
    return CliRunner().invoke(app, list(args))


def test_a_campaign_from_the_queue_to_its_end(scene: Scene) -> None:
    queued = tryout("run", "small", "--enqueue-only")
    assert queued.exit_code == 0 and "enqueued 2" in queued.output and scene.plans == []
    done = tryout("run", "small")
    assert done.exit_code == 0 and "Finished: 2 of 2 jobs have their result" in done.output
    # Every line begins with the time, as it may be read days later.
    said = [line for line in done.output.splitlines() if line]
    assert all(re.match(r"\d{1,2} \w{3} \d\d:\d\d  \S", line) for line in said)
    assert tryout("grade", "small").output.endswith("Every run that is to have a result has one.\n")
    assert "2 of 2 jobs have their result" in tryout("status", "small").output


def test_a_campaign_that_waits_for_a_person_ends_with_an_error(scene: Scene) -> None:
    scene.leaves = {ALL[0]: recorded("refused-key")}
    stopped = tryout("run", "small")
    assert stopped.exit_code == 1 and "uv run tryout secrets cloudflare" in stopped.output
    assert tryout("run", "small", "--resume").exit_code == 0


@pytest.mark.parametrize("command", ["run", "grade", "status", "doctor"])
def test_a_campaign_that_is_not_there(scene: Scene, command: str) -> None:
    result = tryout(command, "smal")
    assert result.exit_code == (1 if command == "doctor" else 2)
    assert "There is no campaign named 'smal'. There is: small." in result.output


def test_a_change_needs_a_reason_and_a_reason_a_change(scene: Scene) -> None:
    for args in (["--amend-manifest"], ["--reason", "x"], ["--amend-manifest", "--reason", " "]):
        result = tryout("run", "small", *args)
        assert result.exit_code == 2 and "go together" in result.output
    assert tryout("run", "small", "--amend-manifest", "--reason", "x").exit_code == 0


def test_until_is_the_next_time_that_the_clock_shows_it(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now().astimezone()
    for minutes in (-10, 10):
        at = now + timedelta(minutes=minutes)
        found = cli._next_time(f"{at:%H:%M}")
        assert timedelta(0) < found - now <= timedelta(days=1)
        assert (found.hour, found.minute) == (at.hour, at.minute)
    result = tryout("run", "small", "--until", "half past")
    assert result.exit_code == 2 and "07:30" in result.output


def test_a_mistake_of_its_own_is_told_and_its_details_are_kept(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fails(*args: object) -> None:
        raise ZeroDivisionError("division by zero")

    monkeypatch.setattr(loop, "make", fails)
    result = tryout("run", "small")
    log = config.LOGS / "small.jsonl"
    assert result.exit_code == 1 and "ZeroDivisionError" in result.output
    assert "Every finished run is kept" in result.output and str(log) in result.output
    last = json.loads(log.read_text().splitlines()[-1])
    assert last["step"] == "crashed" and "in fails" in last["detail"]


def test_what_fails_for_ten_minutes_is_no_mistake_and_is_told_in_a_sentence(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    def slow() -> None:
        raise subprocess.TimeoutExpired(["docker", "ps", "-aq"], 60)

    monkeypatch.setattr(leftovers, "sweep", slow)
    result = tryout("run", "small")
    assert result.exit_code == 1 and "mistake" not in result.output
    last = result.output.strip().splitlines()[-1]
    assert "`docker ps` did not end within 60 seconds, again and again for ten minutes" in last
    assert "restart" in last and "uv run tryout run small" in last


def test_ctrl_c_ends_it_and_says_how_to_go_on(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    def pressed(*args: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(loop, "make", pressed)
    result = tryout("run", "small")
    assert result.exit_code == 130
    last = result.output.strip().splitlines()[-1]
    assert "Go on with `uv run tryout run small`" in last and "made again" in last


def test_the_doctor_ends_with_an_error_only_if_something_is_wrong(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    checks = [Check("disk", "ok", "90 GB are free."), Check("power", "warning", "Plug it in.")]
    monkeypatch.setattr(doctor, "doctor", lambda campaign: checks)
    ready = tryout("doctor", "small")
    assert ready.exit_code == 0 and "Ready. Start it with" in ready.output
    checks.append(Check("key", "wrong", "No key is stored."))
    result = tryout("doctor", "small")
    assert result.exit_code == 1 and "Not ready" in result.output
    assert "wrong    key    No key is stored." in result.output


WAITS = """
import signal
import sys
from pathlib import Path
from tests.unit.campaign_world import Scene
from tryout import cli
from tryout.campaign import clock
import time
signal.alarm(60)  # it would wait for ever if its test were killed
scene = Scene(Path(sys.argv[1]), Path(sys.argv[2]))
scene.docker = False
clock.sleep = lambda seconds: time.sleep(seconds)
cli.app(["run", "small"])
"""


def waiting(folder: Path, **how: Any) -> subprocess.Popen[bytes]:
    """The command as a program of its own, which waits for Docker."""
    here = Path(__file__).resolve().parents[2]
    env = {**os.environ, "PYTHONPATH": str(here)}
    argv = [sys.executable, "-c", WAITS, str(folder / "root"), str(folder / "cache")]
    return subprocess.Popen(argv, env=env, cwd=here, **how)


@pytest.mark.parametrize(
    ("sent", "why"), [(signal.SIGINT, "Ctrl-C"), (signal.SIGTERM, "shut down")]
)
def test_a_runner_that_waits_ends_at_once_when_it_is_told_to(
    scene: Scene, tmp_path: Path, sent: signal.Signals, why: str
) -> None:
    process = waiting(tmp_path, stdout=subprocess.PIPE)
    try:
        assert process.stdout is not None
        assert b"Docker does not answer" in process.stdout.readline()
        began = time.monotonic()
        process.send_signal(sent)
        rest = process.communicate(timeout=20)[0]
        assert process.returncode == 130 and b"Stopped" in rest
        assert time.monotonic() - began < 10
        assert why in tryout("status", "small").output
    finally:
        process.kill()
        process.wait(timeout=10)


def test_a_closed_window_ends_it_and_is_no_mistake(scene: Scene, tmp_path: Path) -> None:
    """Nobody is there any more to tell."""
    ours, theirs = os.openpty()
    process = waiting(tmp_path, preexec_fn=lambda: os.login_tty(theirs), pass_fds=[theirs])
    os.close(theirs)
    try:
        said = b""
        while b"Docker does not answer" not in said:
            part = os.read(ours, 4096)
            assert part, said  # it has ended by itself
            said += part
        os.close(ours)
        process.wait(timeout=20)
        log = config.LOGS / "small.jsonl"
        assert "crashed" not in (log.read_text() if log.exists() else "")
        assert "its window was closed" in tryout("status", "small").output
    finally:
        process.kill()
        process.wait(timeout=10)
