"""When a campaign goes on after a pause, also by a clock that was wrong or that is put right."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.unit import campaign_world as world
from tests.unit.campaign_world import ALL, Left, Scene, recorded
from tests.unit.test_campaign_loop import record, used
from tryout.agents.opencode import LIMITS
from tryout.campaign import machine
from tryout.sandbox import allowance, docker
from tryout.spike import Plan

FULL = used(750_000, 24_000)  # two such runs use up a day
RESET = datetime(2026, 12, 25, 0, 5, tzinfo=UTC)  # with the five minutes that we add
A_DAY = timedelta(hours=24, minutes=5)
AGAIN = ALL[1].replace(".a1", ".a2")


@pytest.fixture
def scene(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Scene:
    found = Scene(tmp_path / "root", tmp_path / "cache", monkeypatch.setattr)
    monkeypatch.setattr(docker, "by_label", lambda run_id: [])
    monkeypatch.setattr(docker, "rm_by_label", lambda run_id: [])
    world.build(tmp_path / "root", world.HOSTED_CONFIG)
    return found


def by_our_count(scene: Scene, patch: pytest.MonkeyPatch) -> str:
    scene.leaves = dict.fromkeys(ALL, FULL)
    return ALL[2]


def by_the_service(scene: Scene, patch: pytest.MonkeyPatch) -> str:
    scene.leaves = {ALL[1]: recorded("allowance")}
    return AGAIN


def by_somebody_who_was_faster(scene: Scene, patch: pytest.MonkeyPatch) -> str:
    """Between the look at the allowance and the booking, another program takes the rest."""
    patch.setattr(allowance, "left", lambda now: float(allowance.NEURONS_A_DAY))

    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        FULL(plan, use, staging)
        allowance.book("another", LIMITS["small"], scene.time.now())

    scene.leaves = {ALL[0]: left}
    return AGAIN


@pytest.mark.parametrize("told", [by_our_count, by_the_service, by_somebody_who_was_faster])
def test_a_new_day_of_the_allowance_is_used_from_five_past_midnight_on(
    scene: Scene, monkeypatch: pytest.MonkeyPatch, told: Callable[..., str]
) -> None:
    """The service may count by a clock that is a little late, and a refused run is lost."""
    first_of_the_day = told(scene, monkeypatch)
    assert scene.run() == "finished"
    assert record(first_of_the_day).started_at == RESET


def test_to_go_on_after_a_stop_lifts_no_pause(scene: Scene) -> None:
    """By our own count there would be room."""
    scene.leaves = {ALL[1]: recorded("allowance")}
    assert scene.run(until=RESET - timedelta(hours=4)) == "time" and scene.names() == ALL[:2]
    assert scene.run(resume=True) == "finished"
    assert record(AGAIN).started_at == RESET


def month_ahead(scene: Scene) -> Left:
    """The clock is a month ahead when the service takes no more for the day, and so the pause that
    is stored ends in a month."""

    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        scene.time.at += timedelta(days=30)
        recorded("allowance")(plan, use, staging)

    return left


def put_right(scene: Scene) -> None:
    scene.time.at -= timedelta(days=30)


def test_a_pause_by_a_wrong_clock_lasts_for_a_day_at_most(scene: Scene) -> None:
    scene.leaves = {ALL[1]: month_ahead(scene)}
    scene.time.later(lambda: put_right(scene), days=30, minutes=45)
    assert scene.run() == "finished"
    right = datetime(2026, 12, 24, 9, 45, tzinfo=UTC)
    assert right < record(AGAIN).started_at <= right + A_DAY + timedelta(minutes=1)
    assert scene.told("clock was wrong", "No pause takes longer than 24 h 5 min")


def test_so_it_is_if_the_clock_is_put_right_while_no_runner_is_at_work(scene: Scene) -> None:
    scene.leaves = {ALL[1]: month_ahead(scene)}
    # The runner ends at once, as after the pause another run would not end in time.
    end = scene.time.now() + timedelta(days=30, minutes=65)
    assert scene.run(until=end) == "time" and scene.names() == ALL[:2]
    put_right(scene)
    again = scene.time.now()
    # A time that the owner gives is compared with the pause as it is then.
    assert scene.run(until=again + timedelta(days=3)) == "finished"
    assert record(AGAIN).started_at == again + A_DAY


@pytest.mark.parametrize("back", [timedelta(seconds=2), timedelta(minutes=3), timedelta(hours=1)])
def test_a_clock_that_is_put_back_right_after_a_pause_stops_nothing(
    scene: Scene, monkeypatch: pytest.MonkeyPatch, back: timedelta
) -> None:
    """The pause was over a moment ago, and now it is not, which is no fault of Docker."""
    scene.leaves = dict.fromkeys(ALL, FULL)
    moved: list[datetime] = []

    def answers() -> bool:
        """It is asked after the wait, and before a job is taken."""
        if scene.time.now() >= RESET and not moved:
            moved.append(scene.time.now())
            scene.time.at -= back
        return True

    monkeypatch.setattr(machine, "docker_answers", answers)
    assert scene.run() == "finished"
    assert moved == [RESET] and record(ALL[2]).started_at == RESET
    # One for the pause and one at the end. The pause was over, so what is left of it is news again
    # if it takes more than ten minutes.
    long = back > timedelta(minutes=10)
    assert ["allowance" in text for text in scene.notices] == [True, *[True] * long, False]
    assert scene.heard[1] - (RESET - back) <= timedelta(minutes=11) or not long
