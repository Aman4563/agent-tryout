"""The computer sleeps, with its lid closed or its battery empty. No run counts that was lost to
that, nobody is blamed for it, and the owner reads what helps."""

from __future__ import annotations

import os
import sys
import time
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest

from tests.unit import campaign_world as world
from tests.unit.campaign_world import (
    ALL,
    ANSWERED,
    ERROR,
    NO_CONNECTION,
    Left,
    Scene,
    recorded,
    rejected,
    relay_says,
)
from tests.unit.test_campaign_loop import used
from tests.unit.test_campaign_outage import runs
from tryout import config, store
from tryout.campaign import clock, machine
from tryout.campaign.status import status
from tryout.sandbox import allowance, docker
from tryout.schema import RunRecord
from tryout.spike import Plan, SpikeError

FIRST = ALL[0]
ENDED = "relay_ended: the relay reached the end of its time before the run did"


def nth(number: int, first: str = FIRST) -> str:
    return first.replace(".a1", f".a{number}")


@pytest.fixture
def scene(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Scene:
    found = Scene(tmp_path / "root", tmp_path / "cache", monkeypatch.setattr)
    monkeypatch.setattr(docker, "by_label", lambda run_id: [])
    monkeypatch.setattr(docker, "rm_by_label", lambda run_id: [])
    world.build(tmp_path / "root", world.HOSTED_CONFIG)
    return found


def asleep(scene: Scene, left: Left, **time: float) -> Left:
    """The lid is closed for this long while the agent is at work."""

    def then(plan: Plan, use: allowance.Use, staging: Path) -> None:
        scene.time.close_lid(**time)
        left(plan, use, staging)

    return then


def record(run_id: str) -> RunRecord:
    folder = store.run_dir(world.CAMPAIGN, run_id)
    return RunRecord.model_validate_json((folder / "run.json").read_bytes())


def not_made(plan: Plan, use: allowance.Use, staging: Path) -> None:
    raise SpikeError("docker did not answer")


def not_read(plan: Plan, use: allowance.Use, staging: Path) -> None:
    recorded("fix")(plan, use, staging)
    (staging / "meta.json").write_text('{"argv": ')


LOST: dict[str, Left] = {
    "the relay's time was up": relay_says(ANSWERED, by_itself=True, void_reason=ENDED),
    "it lost its model": relay_says(ANSWERED, ANSWERED, NO_CONNECTION, exit=1),
    "it never had one": relay_says(NO_CONNECTION, exit=1),
    "it asked in vain until its time was up": relay_says(ANSWERED, ERROR, exit=143, timed_out=True),
    "docker was not back": recorded("fix", void_reason="proxy_not_stopped: it did not answer"),
    "the relay was gone": recorded("fix", void_reason="relay_log_incomplete: a line is damaged"),
    "it could not be made": not_made,
    "it could not be read": not_read,
}


@pytest.mark.parametrize("left", LOST.values(), ids=LOST)
def test_a_run_that_a_sleep_spoiled_is_made_again_at_once(scene: Scene, left: Left) -> None:
    scene.leaves = {FIRST: asleep(scene, left, hours=2, minutes=40)}
    assert scene.run() == "finished"
    first = record(FIRST)
    assert first.exit == "harness_error" and first.given_back is None and FIRST not in scene.graded
    assert first.harness_reason == "asleep: the computer slept for 2 h 40 min during the run"
    assert record(nth(2)).started_at == first.ended_at
    assert scene.told("lost to a sleep of this computer")
    [notice] = [text for text in scene.notices if "slept" in text]
    assert "2 h 40 min" in notice and "charger" in notice and "lid open" in notice
    page = config.REPO_ROOT / "campaigns" / world.CAMPAIGN / "days" / "2026-12-24.md"
    assert "- 09:00 to 11:50: this computer slept for 2 h 40 min." in page.read_text()


def test_it_stops_nothing_however_often_it_happens(scene: Scene) -> None:
    """The lid is closed in twelve runs of one job. That is more than a job can have, and none of
    them is one of those."""
    lost = list(LOST.values())
    scene.leaves = {nth(n): asleep(scene, lost[n % len(lost)], hours=26) for n in range(1, 13)}
    assert scene.run() == "finished"
    assert scene.jobs()[nth(13)] == "done" and record(nth(13)).exit == "ok"


@pytest.mark.parametrize("left", [not_made, not_read])
def test_sleeps_before_the_agent_starts_or_while_its_run_is_read_stop_nothing_either(
    scene: Scene, left: Left
) -> None:
    """Without a sleep, the third such run in a row would have stopped the lane."""
    scene.leaves = {nth(n): asleep(scene, left, hours=1) for n in range(1, 6)}
    assert scene.run() == "finished" and scene.jobs()[nth(6)] == "done"


def test_a_sleep_ends_no_row_of_faults_and_is_none_of_them(scene: Scene) -> None:
    ours = recorded("fix", void_reason="proxy_not_stopped: x")
    slept = asleep(scene, LOST["it never had one"], hours=3)
    # The first job's fourth run would come after the other jobs, so the row goes on with those.
    scene.leaves = {nth(1): ours, nth(2): slept, nth(3): ours, ALL[1]: slept, nth(2, ALL[1]): ours}
    assert scene.run() == "stopped" and scene.names()[-1] == nth(2, ALL[1])


def test_a_sleep_in_an_outage_neither_lengthens_nor_ends_it(scene: Scene) -> None:
    down = LOST["it never had one"]
    scene.leaves = {nth(1): down, nth(2): asleep(scene, down, hours=3), nth(3): down}
    assert scene.run() == "finished"
    # The run after its third is another job's.
    pauses = [later.started_at - run.ended_at for run, later in pairwise(runs()[:4])]
    assert pauses == [timedelta(minutes=30), timedelta(), timedelta(hours=1)]


COUNTS: dict[str, tuple[Left, str]] = {
    "it ended well": (recorded("fix"), "ok"),
    "its own time was up": (relay_says(ANSWERED, exit=143, timed_out=True), "timeout"),
    "the service came back": (relay_says(ANSWERED, NO_CONNECTION, ANSWERED), "ok"),
    "it was refused a request": (relay_says(ANSWERED, rejected(400), exit=1), "request_rejected"),
}


@pytest.mark.parametrize(("left", "exit_"), COUNTS.values(), ids=COUNTS)
def test_a_run_that_got_through_a_sleep_counts(scene: Scene, left: Left, exit_: str) -> None:
    """The time limit stands still in a sleep, so the agent had all of its time."""
    scene.leaves = {FIRST: asleep(scene, left, hours=8)}
    assert scene.run() == "finished"
    assert record(FIRST).exit == exit_ and scene.graded[0] == FIRST
    # The owner hears of it all the same: nothing was done for eight hours.
    assert any("slept for 8 h" in text for text in scene.notices)


def test_a_model_that_is_gone_stops_the_lane_also_after_a_sleep(scene: Scene) -> None:
    scene.leaves = {FIRST: asleep(scene, relay_says(rejected(404), exit=1), hours=8)}
    assert scene.run() == "stopped" and scene.told("with the status 404")


def test_a_clock_that_is_put_right_is_no_sleep(scene: Scene) -> None:
    scene.leaves = {FIRST: asleep(scene, LOST["it never had one"], seconds=40)}
    assert scene.run() == "finished"
    assert (record(FIRST).harness_reason or "").startswith("no_answer: ")
    assert not any("slept" in text for text in scene.notices)


def test_a_relay_whose_time_was_up_is_not_blamed_even_if_no_sleep_was_seen(scene: Scene) -> None:
    scene.leaves = {nth(n): LOST["the relay's time was up"] for n in range(1, 5)}
    assert scene.run() == "finished"
    assert (record(FIRST).harness_reason or "").startswith("asleep: the relay reached the end")


# --- Asleep while it waits ---


def test_a_wait_that_was_slept_through_is_told_on_waking_up(scene: Scene) -> None:
    scene.leaves = dict.fromkeys(ALL, used(750_000, 24_000))
    # The lid is closed at 22:20, and the wait was to end at 00:05.
    scene.time.later(lambda: scene.time.close_lid(hours=9), hours=13, minutes=20)
    assert scene.run() == "finished"
    assert record(ALL[2]).started_at == datetime(2026, 12, 25, 7, 20, tzinfo=UTC)
    slept = [text for text in scene.notices if "slept" in text]
    assert len(slept) == 1 and "7 h 15 min" in slept[0] and "lid open" in slept[0]
    days = config.REPO_ROOT / "campaigns" / world.CAMPAIGN / "days"
    page = (days / "2026-12-25.md").read_text()
    assert "- 09:20 on 24 December to 00:05: the day's free allowance is used up." in page
    assert "- 00:05 to 07:20: this computer slept for 7 h 15 min." in page
    assert sum("allowance" in text for text in scene.notices) == 1


def test_a_short_sleep_after_a_wait_is_not_told(scene: Scene) -> None:
    scene.leaves = dict.fromkeys(ALL, used(750_000, 24_000))
    scene.time.later(lambda: scene.time.close_lid(hours=1, minutes=5), hours=14)
    assert scene.run() == "finished"
    assert not any("slept" in text for text in scene.notices)


# --- Kept awake ---


@pytest.fixture
def caffeinate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A stand-in that writes down how it was called, and stays."""
    folder, calls = tmp_path / "bin", tmp_path / "calls"
    folder.mkdir()
    path = folder / "caffeinate"
    path.write_text(f'#!/bin/sh\necho "$*" > "{calls}"\nexec sleep 60\n')
    path.chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    return calls


def test_a_mac_is_kept_awake_for_as_long_as_the_runner_lives(
    caffeinate: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    with machine.kept_awake() as process:
        assert process is not None
        give_up = time.monotonic() + 20
        while not (caffeinate.exists() and caffeinate.read_text()):
            assert time.monotonic() < give_up
            time.sleep(0.02)
        assert process.poll() is None
    assert caffeinate.read_text().split() == ["-i", "-w", str(os.getpid())]
    assert process.poll() is not None


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_without_that_command_the_runner_works_all_the_same(
    platform: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setenv("PATH", "/nowhere")
    with machine.kept_awake() as process:
        assert process is None


def test_the_runner_keeps_it_awake_and_a_question_does_not(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import nullcontext

    asked: list[str] = []

    def kept_awake() -> Any:
        asked.append("yes")
        return nullcontext()

    monkeypatch.setattr(machine, "kept_awake", kept_awake)
    scene.run(enqueue_only=True)
    status(world.CAMPAIGN)
    assert asked == []
    scene.run()
    assert asked == ["yes"]


def test_the_time_awake_is_that_of_a_clock_that_stands_still_in_sleep() -> None:
    with clock.watched():
        before = clock.awake()
        time.sleep(0.05)
        assert 0.04 < clock.awake() - before < 5 and clock.slept() < timedelta(seconds=1)
    if sys.platform == "darwin":
        # The one that goes on in a sleep would be CLOCK_MONOTONIC here.
        assert abs(clock.awake() - time.clock_gettime(time.CLOCK_UPTIME_RAW)) < 1
