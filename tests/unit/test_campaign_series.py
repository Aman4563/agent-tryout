"""Thirteen days of a campaign with nobody beside it, played in a few seconds, and in them whatever
can happen to a laptop in that time. In the end every job has a result that the model gave, and
nothing stood still for more than ten minutes without a word."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path

import pytest

from tests.unit import campaign_world as world
from tests.unit.campaign_world import ANSWERED, NO_CONNECTION, Scene, relay_says
from tests.unit.test_campaign_loop import used
from tryout import config, store
from tryout.campaign import ending, stills
from tryout.campaign.status import status
from tryout.grade.failure import not_graded
from tryout.sandbox import allowance, docker
from tryout.spike import Plan

LONG = timedelta(minutes=10)
FULL = used(750_000, 24_000)  # two such runs use up a day
DOWN = relay_says(*[NO_CONNECTION] * 5, exit=1)
SPOILED = relay_says(ANSWERED, NO_CONNECTION, exit=1)


class PowerCut(BaseException):
    """Nothing in the runner is prepared for it."""


def on(day: int, hour: int, minute: int = 0) -> datetime:
    """The first of January is day 32, so that the days can be counted."""
    return datetime(2026, 12, 1, hour, minute, tzinfo=UTC) + timedelta(days=day - 1)


DAY = "the day's free allowance is used up"
SLEPT = "The campaign stood still meanwhile, and goes on now. Keep the charger in and the lid open"
TOLD = [
    (on(24, 9, 30), DAY),
    (on(25, 2, 5), "has answered none of 3 runs"),  # the first of them began at 00:05
    (on(26, 3, 15), DAY),
    (on(27, 7, 0), f"slept for 6 h 55 min. {SLEPT}"),
    (on(27, 7, 30), DAY),
    (on(28, 0, 15), "Docker does not answer. Start Docker Desktop"),
    (on(28, 1, 30), DAY),
    # On the 29th the disk was full for seven minutes.
    (on(29, 0, 42), DAY),
    (on(30, 0, 15), "Less than 20 GB of the disk are free. `uv run tryout status small` says what"),
    (on(30, 9, 30), DAY),
    # On the 31st there was no power, and the owner found that out by looking.
    (on(31, 8, 20), DAY),
    (on(32, 0, 25), DAY),
    (on(33, 0, 35), DAY),
    (on(34, 3, 15), f"slept for 3 h. {SLEPT}"),
    (on(34, 3, 35), DAY),
    (on(35, 0, 35), DAY),
    (on(36, 0, 35), DAY),
    (on(37, 0, 15), "Finished: 22 of 22 jobs have their result. Build the report"),
]


def test_thirteen_days_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    scene = Scene(tmp_path / "root", tmp_path / "cache", monkeypatch.setattr)
    monkeypatch.setattr(docker, "by_label", lambda run_id: [])
    monkeypatch.setattr(docker, "rm_by_label", lambda run_id: [])
    world.build(tmp_path / "root", world.HOSTED_CONFIG, samples=11)
    time = scene.time
    once: list[str] = []

    def then(moment: datetime, do: Callable[[], None]) -> None:
        time.later(do, seconds=(moment - time.now()).total_seconds())

    def disk(free: float) -> Callable[[], None]:
        return lambda: setattr(scene, "disk", free)

    def at_work(plan: Plan, use: allowance.Use, staging: Path) -> None:
        """What happens while an agent is at work."""
        now = time.now()
        if on(24, 23) <= now < on(25, 23):  # the model's service is down
            DOWN(plan, use, staging)
        elif now >= on(31, 0) and "power" not in once:
            once.append("power")
            raise PowerCut
        elif now >= on(34, 0) and "lid" not in once:
            once.append("lid")
            time.close_lid(hours=3)
            SPOILED(plan, use, staging)
        else:
            FULL(plan, use, staging)

    def pressed() -> None:
        raise KeyboardInterrupt

    scene.service = lambda: at_work
    then(on(26, 22), lambda: time.close_lid(hours=9))
    scene.gone("docker", on(28, 0) - time.now(), timedelta(hours=1))
    then(on(29, 0), disk(12))
    then(on(29, 0, 12), disk(90))
    then(on(30, 0), disk(12))
    assert scene.run() == "stopped"

    time.at = on(30, 9)  # the owner makes some room, and goes on
    scene.disk = 90
    with pytest.raises(PowerCut):
        scene.run(resume=True)

    time.at = on(31, 8)
    then(on(33, 12), pressed)
    with pytest.raises(KeyboardInterrupt):
        scene.run()

    time.at = on(33, 20)
    assert scene.run() == "finished"

    # Every job has one result, of a run in which the model answered and which nothing cut short.
    runs = sorted(store.list_runs(world.CAMPAIGN), key=lambda run: run.started_at)
    results = [run for run in runs if not not_graded(run)]
    assert Counter((run.task_id, run.sample) for run in results) == {
        (task_id, sample): 1 for task_id in world.TASKS for sample in range(1, 12)
    }
    folders = {run.run_id: store.run_dir(world.CAMPAIGN, run.run_id) for run in runs}
    assert all(run.exit == "ok" and ending.answered(folders[run.run_id]) for run in results)
    assert sorted(scene.graded) == sorted(run.run_id for run in results)
    # Seven were made in the outage, and one was lost to the lid.
    assert len(runs) == 22 + 7 + 1 and set(scene.jobs().values()) == {"done"}
    # No more was used on a day than it gives for free, and nothing is left of a dead run.
    assert max(Counter(run.started_at.date() for run in results).values()) == 2
    assert list(config.STAGING.iterdir()) == []

    # The owner heard of it, each time what it was and what to do, and not more often than that.
    heard = list(zip(scene.heard, scene.notices, strict=True))
    assert [when.replace(second=0) for when, _ in heard] == [when for when, _ in TOLD]
    for (_, text), (_, said) in zip(heard, TOLD, strict=True):
        assert said in text
    # Whenever no run was made for long, the file says why, and so does the page of each day.
    kept = stills.look(world.CAMPAIGN).stills
    for earlier, later in pairwise(runs):
        known = timedelta()
        for still in kept:
            assert still.ended is not None
            begin, end = max(still.since, earlier.ended_at), min(still.ended, later.started_at)
            known += max(timedelta(), end - begin)
        assert later.started_at - earlier.ended_at - known <= LONG, earlier.run_id
    days = config.REPO_ROOT / "campaigns" / world.CAMPAIGN / "days"
    for still in kept:
        for day in still.days():
            assert f": {still.reason}." in (days / f"{day.isoformat()}.md").read_text()
    assert (
        "- 00:15 to 09:00: too little of the disk is free." in (days / "2026-12-30.md").read_text()
    )
    # A page is written again when a standstill of its day is over. It stays one of its day.
    old = (days / "2026-12-26.md").read_text()
    assert old.endswith("\n4 of 22 jobs have their result.\n")
    assert status(world.CAMPAIGN).startswith("Campaign small: 22 of 22 jobs have their result.")
