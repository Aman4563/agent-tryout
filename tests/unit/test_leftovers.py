"""What a run that did not end left behind is removed by the next start, and nothing else."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from tryout import config
from tryout.sandbox import leftovers


@pytest.fixture
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The containers, networks and volumes of a stand-in docker, one file each."""
    made, bin_ = tmp_path / "state", tmp_path / "bin"
    made.mkdir()
    bin_.mkdir()
    stand_in = Path(__file__).with_name("stand_in_docker.py")
    (bin_ / "docker").write_text(f'#!/bin/sh\nexec "{sys.executable}" -S "{stand_in}" "$@"\n')
    (bin_ / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("STAND_IN_STATE", str(made))
    monkeypatch.setattr(config, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(config, "STAGING", tmp_path / "cache" / "staging")
    return made


def left_behind(state: Path, run_id: str) -> Path:
    """What a run that was killed leaves: its things in docker, its lock file, nobody holding it,
    and output that was never cleared of secrets."""
    for name in (f"container relay-{run_id}", f"network tryout-int-{run_id}",
                 f"volume tryout-ws-{run_id}"):  # fmt: skip
        (state / name).write_text(run_id)
    (config.CACHE / "runs").mkdir(parents=True, exist_ok=True)
    (config.CACHE / "runs" / f"{run_id}.lock").touch()
    staging = config.STAGING / run_id
    staging.mkdir(parents=True)
    (staging / "native.ndjson").write_text("unredacted")
    return staging


def names(state: Path) -> set[str]:
    return {path.name for path in state.iterdir() if " " in path.name}


def test_the_next_start_removes_what_a_dead_run_left_and_says_so(
    state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    staging = left_behind(state, "spike-dead")
    leftovers.sweep()
    assert names(state) == set() and not staging.exists()
    assert list((config.CACHE / "runs").iterdir()) == []
    said = capsys.readouterr().err
    for word in ("spike-dead", "relay-spike-dead", "tryout-int-spike-dead", "tryout-ws-spike-dead"):
        assert word in said


def test_a_run_that_is_going_on_is_left_alone(
    state: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with leftovers.held("spike-live"):
        staging = left_behind(state, "spike-live")
        leftovers.sweep()
        assert len(names(state)) == 3 and staging.exists()
    assert capsys.readouterr().err == ""


def test_what_is_not_a_run_of_ours_is_left_alone(state: Path) -> None:
    """Another program may label its containers the same way, such as this project's tests."""
    (state / "container agent-test-1").write_text("test-1")
    leftovers.sweep()
    assert names(state) == {"container agent-test-1"}


def test_the_output_of_a_run_that_was_cleared_is_kept(state: Path) -> None:
    staging = left_behind(state, "spike-done")
    (staging / "meta.json").write_text("{}")  # written last, once all else is cleared
    leftovers.sweep()
    assert names(state) == set() and staging.exists()


def test_what_cannot_be_removed_is_named_and_tried_again(
    state: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    left_behind(state, "spike-stuck")
    path = os.environ["PATH"]
    monkeypatch.setenv("PATH", "/nowhere")  # no docker to ask
    leftovers.sweep()
    assert "could not" in capsys.readouterr().err
    assert (config.CACHE / "runs" / "spike-stuck.lock").exists()
    monkeypatch.setenv("PATH", path)
    leftovers.sweep()
    assert names(state) == set()


def test_a_run_that_ended_well_leaves_nothing_to_look_for(state: Path) -> None:
    with leftovers.held("spike-fine"):
        leftovers.forget("spike-fine")
    assert list((config.CACHE / "runs").iterdir()) == []
