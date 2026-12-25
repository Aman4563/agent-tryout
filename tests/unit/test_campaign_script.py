"""The script that starts a campaign, with stand-ins for all that it calls."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "campaign.sh"


def stand_in(folder: Path, name: str, body: str) -> None:
    path = folder / name
    path.write_text(f'#!/bin/sh\necho "{name} $*" >> "$CALLS"\n{body}\n')
    path.chmod(0o755)


@pytest.fixture
def bin_(tmp_path: Path) -> Path:
    folder = tmp_path / "bin"
    folder.mkdir()
    stand_in(folder, "pmset", "echo \"Now drawing from 'AC Power'\"")
    stand_in(folder, "caffeinate", 'shift; exec "$@"')
    stand_in(folder, "uv", 'if [ "$3" = doctor ]; then echo "doctor words"; exit "$DOCTOR"; fi')
    return folder


def start(bin_: Path, *args: str, doctor: int = 0) -> tuple[subprocess.CompletedProcess[str], str]:
    calls = bin_.parent / "calls"
    calls.write_text("")
    env = {
        "PATH": f"{bin_}{os.pathsep}{os.environ['PATH']}",
        "CALLS": str(calls),
        "DOCTOR": str(doctor),
    }
    done = subprocess.run(
        [str(SCRIPT), *args], capture_output=True, text=True, env=env, cwd=bin_, timeout=60
    )
    return done, calls.read_text()


def test_it_checks_and_then_runs_awake(bin_: Path) -> None:
    done, calls = start(bin_, "click-1")
    assert done.returncode == 0, done.stderr
    assert calls.splitlines() == [
        "pmset -g batt",
        "uv run tryout doctor click-1",
        "caffeinate -i uv run tryout run click-1",
        "uv run tryout run click-1",
    ]


def test_further_arguments_go_to_the_run(bin_: Path) -> None:
    _, calls = start(bin_, "click-1", "--resume", "--until", "23:30")
    assert calls.splitlines()[-1] == "uv run tryout run click-1 --resume --until 23:30"


def test_on_battery_nothing_is_started(bin_: Path) -> None:
    stand_in(bin_, "pmset", "echo \"Now drawing from 'Battery Power'\"")
    done, calls = start(bin_, "click-1")
    assert done.returncode == 1 and "battery" in done.stderr
    assert calls.splitlines() == ["pmset -g batt"]


def test_what_is_missing_is_said_and_nothing_is_run(bin_: Path) -> None:
    done, calls = start(bin_, "click-1", doctor=1)
    assert done.returncode == 1 and "doctor words" in done.stdout
    assert "tryout run" not in calls


def test_it_wants_the_name_of_a_campaign(bin_: Path) -> None:
    done, calls = start(bin_)
    assert done.returncode == 2 and "campaign.sh NAME" in done.stderr
    assert calls == ""
