"""Whatever makes a campaign stand still for more than ten minutes is said: a notice on the screen,
a reason in ``status`` and a line in the page of the day. And no runner ends without a word."""

from __future__ import annotations

import errno
import signal
import sqlite3
import subprocess
from collections import Counter
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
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
    relay_says,
    solved,
)
from tests.unit.test_campaign_loop import used
from tryout import config, store
from tryout.campaign import loop, machine, manifest, notes, run, stills
from tryout.campaign.lock import alone
from tryout.campaign.patience import GaveUp
from tryout.campaign.setup import Refused
from tryout.campaign.status import status
from tryout.queue import db
from tryout.sandbox import allowance, docker, leftovers
from tryout.schema import Grading, RunRecord
from tryout.spike import Plan

FIRST = ALL[0]
MINUTE = timedelta(minutes=1)
FULL_DAY = used(750_000, 24_000)  # two of these are all that a day has
SLOW = subprocess.TimeoutExpired(["docker", "info", "--format", "x"], 60)


@pytest.fixture
def scene(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Scene:
    found = Scene(tmp_path / "root", tmp_path / "cache", monkeypatch.setattr)
    monkeypatch.setattr(docker, "by_label", lambda run_id: [])
    monkeypatch.setattr(docker, "rm_by_label", lambda run_id: [])
    world.build(tmp_path / "root", world.HOSTED_CONFIG)
    return found


def record(run_id: str) -> RunRecord:
    folder = store.run_dir(world.CAMPAIGN, run_id)
    return RunRecord.model_validate_json((folder / "run.json").read_bytes())


def page(day: int) -> str:
    folder = config.REPO_ROOT / "campaigns" / world.CAMPAIGN / "days"
    return (folder / f"2026-12-{day}.md").read_text()


def looks(scene: Scene, seen: list[str], **time: float) -> None:
    """The owner asks how it stands, this long from now."""
    scene.time.later(lambda: seen.append(status(world.CAMPAIGN)), **time)


def here(moment: datetime) -> str:
    return f"{moment.astimezone():%H:%M on %-d %B}"


# --- Waiting ---


@pytest.mark.parametrize(
    ("what", "reason"),
    [("docker", "Docker does not answer"), ("network", "service cannot be reached")],
)
def test_what_is_waited_for_is_told_after_ten_minutes_and_once(
    scene: Scene, what: str, reason: str
) -> None:
    seen: list[str] = []
    began = scene.time.now()
    scene.gone(what, 5 * MINUTE, timedelta(days=3))
    looks(scene, seen, hours=30)
    assert scene.run() == "finished"
    told = [(at, text) for at, text in zip(scene.heard, scene.notices, strict=True)]
    assert [reason in text for _, text in told] == [True, False], told
    # The first run had ended at 9:10, and then it was missed.
    since = began + 10 * MINUTE
    assert 10 * MINUTE < told[0][0] - since <= 11 * MINUTE and here(since) in told[0][1]
    assert reason in seen[0] and here(since) in seen[0] and "by itself" in seen[0]
    # Each of the four days says so, also those without a run.
    assert "- 09:10 to 09:05 on 27 December: " in page(24) and reason in page(24)
    for day in (25, 26):
        assert reason in page(day) and "No run ended on this day" in page(day)
    assert reason in page(27) and ALL[1] in page(27)


def test_what_is_over_within_ten_minutes_is_not_told(scene: Scene) -> None:
    scene.gone("docker", 5 * MINUTE, 14 * MINUTE)
    assert scene.run() == "finished"
    assert len(scene.notices) == 1 and "Finished" in scene.notices[0]
    assert scene.told("Docker does not answer") and "Docker" not in page(24)


def test_a_docker_that_comes_and_goes_is_told_too(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each gap alone is short, and nothing gets done for an hour."""
    began = scene.time.now()
    fails(monkeypatch, "sweep", SLOW, lambda: scene.time.now() < began + 60 * MINUTE)
    for minutes in range(0, 60, 6):
        scene.gone("docker", minutes * MINUTE, 5 * MINUTE)
    assert scene.run() == "finished"
    assert 10 * MINUTE < scene.heard[0] - began <= 12 * MINUTE
    # Each of the two reasons once, and not every ten minutes.
    assert 2 <= len(scene.notices) <= 3 and "Finished" in scene.notices[-1]


def test_docker_that_is_gone_after_every_run_is_told_every_time(scene: Scene) -> None:
    """That is four times for four runs: the hidden tests run in containers, so the last run too has
    no result without Docker. There is no limit for a day as for room on the disk, which comes and
    goes by itself: somebody has to start Docker each time."""

    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        recorded("fix")(plan, use, staging)
        scene.docker = False
        scene.time.later(lambda: setattr(scene, "docker", True), minutes=20)

    scene.service = lambda: left
    assert scene.run() == "finished"
    assert sum("Docker does not answer" in text for text in scene.notices) == len(ALL)


# --- What comes back ---

DOCKER, NETWORK = "Docker does not answer", "service cannot be reached"
LITTLE, ALLOWANCE = "too little of the disk is free", "allowance is used up"
DAYS = timedelta(days=2)


def after_the_first(
    scene: Scene, monkeypatch: pytest.MonkeyPatch, then: Callable[[], None]
) -> None:
    """Something happens as soon as the first run has its result, so no run and no grading is made
    from then on. No step works without Docker."""

    def graded(found: RunRecord) -> Grading:
        then()
        return solved(found)

    scene.grades = {FIRST: graded}
    fails(monkeypatch, "sweep", SLOW, lambda: not scene.docker)


def docker_again_at_once(scene: Scene, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Somebody starts Docker, and it is gone again before anything was done with it."""
    started = scene.time.now() + 70 * MINUTE

    def then() -> None:
        scene.docker = False
        scene.gone("docker", 62 * MINUTE, DAYS)
        scene.time.later(lambda: setattr(scene, "docker", True), hours=1)

    after_the_first(scene, monkeypatch, then)
    fails(monkeypatch, "sweep", SLOW, lambda: started <= scene.time.now() < started + 3 * MINUTE)
    return [("24 09:20", DOCKER), ("24 10:22", DOCKER)]


def docker_and_the_network_in_turn(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> list[tuple[str, str]]:
    def then() -> None:
        scene.docker = False
        scene.gone("network", 50 * MINUTE, 70 * MINUTE)
        scene.time.later(lambda: setattr(scene, "docker", True), hours=1)
        scene.gone("docker", 110 * MINUTE, DAYS)

    after_the_first(scene, monkeypatch, then)
    return [("24 09:20", DOCKER), ("24 10:20", NETWORK), ("24 11:20", DOCKER)]


def room_before_and_after_the_end_of_the_day(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> list[tuple[str, str]]:
    """The last run of the day was made, so there is none before the next day."""
    scene.leaves = dict.fromkeys(ALL, FULL_DAY)
    for hours, free in ((0.3, 12.0), (2, 90.0), (12, 12.0), (72, 90.0)):
        scene.time.later(lambda free=free: setattr(scene, "disk", free), hours=hours)
    return [("24 09:30", LITTLE), ("24 11:10", ALLOWANCE), ("25 00:15", LITTLE)]


@pytest.mark.parametrize(
    "happens",
    [
        docker_again_at_once,
        docker_and_the_network_in_turn,
        room_before_and_after_the_end_of_the_day,
    ],
)
def test_what_comes_back_and_lasts_is_told_again_though_nothing_was_done_in_between(
    scene: Scene, monkeypatch: pytest.MonkeyPatch, happens: Callable[..., list[tuple[str, str]]]
) -> None:
    """Whoever was told once and put it right would never hear of it for days."""
    expected = happens(scene, monkeypatch)
    assert scene.run() == "finished"
    told = list(zip(scene.heard, scene.notices, strict=True))[:-1]
    assert [f"{at:%d %H:%M}" for at, _ in told] == [at for at, _ in expected]
    for (_, text), (_, reason) in zip(told, expected, strict=True):
        assert reason in text


def power_fails() -> None:
    raise SystemExit(9)


def test_so_it_is_if_it_was_over_before_the_power_failed(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    def then() -> None:
        scene.docker = False
        scene.time.later(lambda: setattr(scene, "docker", True), hours=1)
        scene.gone("network", 50 * MINUTE, 60 * MINUTE)
        scene.time.later(power_fails, minutes=62)

    after_the_first(scene, monkeypatch, then)
    with pytest.raises(SystemExit):
        scene.run()
    scene.docker = False
    scene.time.later(lambda: setattr(scene, "docker", True), days=2)
    assert scene.run() == "finished"
    told = [at for at, text in zip(scene.heard, scene.notices, strict=True) if DOCKER in text]
    assert [f"{at:%d %H:%M}" for at in told] == ["24 09:20", "24 10:22"]


def test_so_it_is_if_somebody_put_it_right_while_no_runner_was_at_work(scene: Scene) -> None:
    """The computer was restarted for it. There is no run before the next day, and then Docker is
    gone once more."""

    def graded(found: RunRecord) -> Grading:
        scene.docker = False
        scene.time.later(power_fails, minutes=30)
        return solved(found)

    scene.leaves = dict.fromkeys(ALL, FULL_DAY)
    scene.grades = {ALL[1]: graded}
    with pytest.raises(SystemExit):
        scene.run()
    scene.docker = True
    scene.gone("docker", timedelta(hours=8), DAYS)
    assert scene.run() == "finished"
    told = [at for at, text in zip(scene.heard, scene.notices, strict=True) if DOCKER in text]
    assert [f"{at:%d %H:%M}" for at in told] == ["24 09:30", "25 00:15"]


def test_after_a_run_whatever_comes_is_new(scene: Scene, monkeypatch: pytest.MonkeyPatch) -> None:
    """Docker is gone again at once, and then the network: each of them for less than ten minutes,
    but nothing is done for fourteen."""

    def second(found: RunRecord) -> Grading:
        scene.docker = False
        scene.time.later(lambda: setattr(scene, "docker", True), minutes=7)
        scene.gone("network", 6 * MINUTE, 8 * MINUTE)
        return solved(found)

    def first() -> None:
        scene.docker = False
        scene.time.later(lambda: setattr(scene, "docker", True), minutes=20)

    scene.minutes = 3
    after_the_first(scene, monkeypatch, first)
    scene.grades[ALL[1]] = second
    assert scene.run() == "finished"
    told = list(zip(scene.heard, scene.notices, strict=True))[:-1]
    assert [f"{at:%H:%M}" for at, _ in told] == ["09:13", "09:36"]
    assert DOCKER in told[0][1] and NETWORK in told[1][1]
    assert here(record(ALL[1]).ended_at) in told[1][1], "since when nothing was done"


@pytest.mark.parametrize(
    ("left", "reason"),
    [
        (recorded("no-room"), "took no more requests"),
        (relay_says(ANSWERED, ERROR, exit=1), "service failed"),
    ],
    ids=["no room", "it fails"],
)
def test_a_service_that_comes_and_goes_is_told_twice_a_day_at_most(
    scene: Scene, left: Left, reason: str
) -> None:
    """The campaign waits after each run that it cuts off, more than twenty times a day, and nobody
    can do anything about it."""

    def pressed() -> None:
        raise KeyboardInterrupt

    scene.service = lambda: left
    scene.time.later(pressed, days=3)
    with pytest.raises(KeyboardInterrupt):
        scene.run()
    told = [at for at, text in zip(scene.heard, scene.notices, strict=True) if reason in text]
    assert Counter(at.day for at in told) == {24: 2, 25: 2, 26: 2, 27: 2}
    assert page(25).count(reason) > 20, "the page has all of them"


def test_what_is_told_no_more_on_a_day_is_not_mixed_up_with_what_comes_after_it(
    scene: Scene,
) -> None:
    """The third failure of the day has no notice, and the wait for the next day has one."""
    fails_late = relay_says(ANSWERED, ERROR, exit=1)

    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        fails_late(plan, use, staging)
        use.tokens = (250_000, 8_000)  # four of them, and the day is used up

    # The first job's fourth run would come after the other jobs, so the fourth is another's.
    scene.leaves = {FIRST.replace(".a1", f".a{n}"): left for n in (1, 2, 3)} | {ALL[1]: left}
    assert scene.run() == "finished"
    failed, used_up = "the model's service failed, and some time may help", "allowance is used up"
    assert [failed in text for text in scene.notices] == [True, True, False, False]
    assert used_up in scene.notices[2] and here(record(FIRST).ended_at) not in scene.notices[2]
    lines = [line for line in page(24).splitlines() if line.startswith("- ")]
    assert lines[-2:] == [
        f"- 11:10 to 11:40: {failed}.",
        "- 11:40 to 00:05 on 25 December: the day's free allowance is used up.",
    ]
    assert here(datetime(2026, 12, 24, 11, 40, tzinfo=UTC)) in scene.notices[2]


def test_the_wait_for_the_next_day_is_told_with_its_end(scene: Scene) -> None:
    seen: list[str] = []
    scene.leaves = dict.fromkeys(ALL, FULL_DAY)
    looks(scene, seen, hours=6)
    assert scene.run() == "finished"
    since, until = (
        datetime(2026, 12, 24, 9, 20, tzinfo=UTC),
        datetime(2026, 12, 25, 0, 5, tzinfo=UTC),
    )
    [notice] = [text for text in scene.notices if "allowance is used up" in text]
    for text in (notice, seen[0]):
        assert here(since) in text and here(until) in text
    assert "- 09:20 to 00:05 on 25 December: the day's free allowance is used up." in page(24)
    assert page(24).count("allowance is used up") == 1
    assert "- 09:20 on 24 December to 00:05: the day's free allowance is used up." in page(25)


def test_an_outage_is_in_the_status_and_on_the_page_from_the_first_pause_on(scene: Scene) -> None:
    seen: list[str] = []
    back = scene.time.now() + timedelta(hours=4)
    down = relay_says(NO_CONNECTION, exit=1)
    scene.service = lambda: down if scene.time.now() < back else None
    looks(scene, seen, minutes=30)
    looks(scene, seen, hours=3)
    assert scene.run() == "finished"
    began = record(FIRST).started_at
    for said in seen:
        assert "gives no answer" in said and here(began) in said
    # One line for all its pauses: from the first run without an answer to the first with one.
    lines = [line for line in page(24).splitlines() if "gives no answer" in line]
    answered = record(ALL[1]).started_at  # the first job has had three runs by then
    assert lines == [f"- 09:00 to {answered:%H:%M}: the model's service gives no answer."]


def test_status_tells_an_outage_also_while_it_tries_again(scene: Scene) -> None:
    seen: list[str] = []

    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        seen.append(status(world.CAMPAIGN))
        recorded("fix")(plan, use, staging)

    down = relay_says(NO_CONNECTION, exit=1)
    scene.leaves = {FIRST: down, FIRST.replace(".a1", ".a2"): left}
    assert scene.run() == "finished"
    assert "none of 1 run since" in seen[0] and "Now: click-1" in seen[0]


# --- A restart in the middle ---


@pytest.mark.parametrize("stop", [KeyboardInterrupt(), KeyboardInterrupt(signal.SIGHUP)])
def test_a_restart_keeps_since_when_and_tells_it_once_more(
    scene: Scene, stop: KeyboardInterrupt
) -> None:
    def ends() -> None:
        raise stop

    scene.docker = False
    scene.time.later(ends, minutes=40)
    with pytest.raises(KeyboardInterrupt):
        scene.run()
    assert sum("Docker does not answer" in text for text in scene.notices) == 1
    seen: list[str] = []
    looks(scene, seen, minutes=20)
    scene.time.later(lambda: setattr(scene, "docker", True), minutes=60)
    assert scene.run() == "finished"
    # The second runner stood still for it for more than ten minutes, so it said so as well.
    assert sum("Docker does not answer" in text for text in scene.notices) == 2
    assert here(datetime(2026, 12, 24, 9, 0, tzinfo=UTC)) in seen[0]
    assert "- 09:00 to 10:40: Docker does not answer." in page(24)


def test_a_damaged_file_costs_a_notice_and_nothing_else(scene: Scene) -> None:
    scene.leaves = dict.fromkeys(ALL, FULL_DAY)
    scene.run(until=datetime(2026, 12, 24, 20, 0, tzinfo=UTC))
    (config.QUEUE_DIR / f"{world.CAMPAIGN}.stills.json").write_text('{"stills": [')
    assert "2 of 4 jobs" in status(world.CAMPAIGN)
    assert scene.run() == "finished"


def test_after_a_power_cut_the_next_start_says_how_long_nobody_was_at_work(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nobody can say it at that moment."""
    with monkeypatch.context() as patch:
        patch.setattr(loop, "make", lambda *args: (_ for _ in ()).throw(SystemExit(9)))
        with pytest.raises(SystemExit):
            scene.run()
    scene.time.pass_(hours=7)
    said = status(world.CAMPAIGN)
    assert "No runner is at work" in said and "crash" in said
    assert here(datetime(2026, 12, 24, 9, 0, tzinfo=UTC)) in said
    assert scene.run() == "finished"
    assert "- 09:00 to 16:00: no runner was at work" in page(24)


# --- An end ---

# What a round begins with, a run, its closing, and the start of a runner.
STEPS: dict[str, tuple[Any, str]] = {
    "manifest": (manifest, "keep"),
    "images": (manifest, "images"),
    "queue": (db, "init_db"),
    "jobs": (db, "enqueue"),
    "sweep": (leftovers, "sweep"),
    "claim": (db, "claim_next"),
    "close": (db, "finish"),
    "booking": (allowance, "book"),
    "ledger": (allowance, "left"),
    "sandbox": (run, "run_once"),
}
ERRORS: dict[str, Exception] = {
    "slow": SLOW,
    "failed": subprocess.CalledProcessError(1, ["docker", "ps"], stderr=b"context gone\n"),
    "locked": sqlite3.OperationalError("database is locked"),
    "full": OSError(errno.ENOSPC, "No space left on device"),
}


def fails(
    monkeypatch: pytest.MonkeyPatch, step: str, error: Exception, while_: Callable[[], bool]
) -> None:
    module, name = STEPS[step]
    works = getattr(module, name)

    def call(*args: Any, **more: Any) -> Any:
        if while_():
            raise error
        return works(*args, **more)

    monkeypatch.setattr(module, name, call)


@pytest.mark.parametrize(
    ("step", "error"),
    [
        *((step, "slow") for step in STEPS),
        *(("close", error) for error in ERRORS if error != "slow"),
    ],
)
def test_an_error_that_passes_ends_nothing_and_costs_nothing(
    scene: Scene, monkeypatch: pytest.MonkeyPatch, step: str, error: str
) -> None:
    lasts = 5 if error == "full" else 9  # there is less than a try a minute then
    over: list[datetime] = []
    seen: list[str] = []

    def fails_still() -> bool:
        if not over:
            over.append(scene.time.now() + lasts * MINUTE)
            looks(scene, seen, minutes=lasts + 4)
        return scene.time.now() < over[0]

    fails(monkeypatch, step, ERRORS[error], fails_still)
    assert scene.run() == "finished"
    # No run was made for nothing, and none was lost, after all these tries.
    assert scene.names() == ALL and set(scene.jobs().values()) == {"done"}
    assert len(scene.notices) == 1
    # The next agent is at work, so nothing stands still.
    assert "Now: click-" in seen[0] and "stood still" not in seen[0]


@pytest.mark.parametrize("step", STEPS)
def test_an_error_that_stays_ends_it_after_ten_minutes_with_a_notice_and_a_reason(
    scene: Scene, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    began = scene.time.now()
    with monkeypatch.context() as patch:
        fails(patch, step, SLOW, lambda: True)
        with pytest.raises(GaveUp, match="docker info"):
            scene.run()
    assert 10 * MINUTE <= scene.heard[0] - began <= 21 * MINUTE
    [notice] = scene.notices
    assert "docker info" in notice and "uv run tryout run small" in notice
    said = status(world.CAMPAIGN)
    assert "No runner is at work" in said and "docker info" in said
    assert here(scene.heard[0]) in said and "uv run tryout run small" in said
    # Whatever the owner does later, nothing is lost.
    assert scene.run() == "finished" and scene.names()[-3:] == ALL[1:]
    assert set(scene.jobs().values()) == {"done"}


@pytest.mark.parametrize("step", STEPS)
def test_an_error_that_nobody_thought_of_ends_it_with_a_notice_and_a_reason(
    scene: Scene, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    with monkeypatch.context() as patch:
        fails(patch, step, ZeroDivisionError("a mistake"), lambda: True)
        with pytest.raises(ZeroDivisionError):
            scene.run()
    [notice] = scene.notices
    assert "ZeroDivisionError" in notice and "uv run tryout run small" in notice
    kept = stills.look(world.CAMPAIGN).stills[-1]
    assert kept.over and "ZeroDivisionError: a mistake" in kept.reason
    assert scene.run() == "finished"


@pytest.mark.parametrize("steps", [("sweep", "close"), ("claim", "close"), ("close", "claim")])
def test_two_errors_with_a_run_between_them_are_not_one_that_stays(
    scene: Scene, monkeypatch: pytest.MonkeyPatch, steps: tuple[str, str]
) -> None:
    """Each is over with the next try, and they are further apart than ten minutes."""
    at: list[datetime] = []

    def once(turn: int) -> bool:
        if len(at) != turn:
            return False
        at.append(scene.time.now())
        return True

    for turn, step in enumerate(steps):
        fails(monkeypatch, step, SLOW, lambda turn=turn: once(turn))
    assert scene.run() == "finished"
    assert len(at) == 2 and len(scene.notices) == 1 and scene.names() == ALL


def test_nor_are_two_errors_with_a_grading_between_them(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A start grades what the last runner did not get to, one run after the other."""

    def pressed(found: RunRecord) -> Grading:
        raise KeyboardInterrupt

    def takes_long(found: RunRecord) -> Grading:
        scene.time.pass_(minutes=12)
        return solved(found)

    scene.grades = {FIRST: pressed}
    with pytest.raises(KeyboardInterrupt):
        scene.run()
    scene.grades = {FIRST: takes_long}
    at: list[datetime] = []
    for step in ("sweep", "close"):
        left = iter([True])  # it fails once

        def fails_once(left: Iterator[bool] = left) -> bool:
            if once := next(left, False):
                at.append(scene.time.now())
            return once

        fails(monkeypatch, step, SLOW, fails_once)
    assert scene.run() == "finished" and scene.names() == ALL
    assert len(at) == 2 and at[1] - at[0] > 10 * MINUTE and len(scene.notices) == 1


def test_a_night_with_a_closed_lid_does_not_use_up_the_ten_minutes(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After it, Docker takes its time to answer again."""
    state = {"slow": True}
    fails(monkeypatch, "sweep", SLOW, lambda: state["slow"])
    scene.time.later(lambda: scene.time.close_lid(hours=8), minutes=5)
    scene.time.later(lambda: state.update(slow=False), hours=8, minutes=8)
    assert scene.run() == "finished"


def test_errors_while_docker_is_gone_are_waited_out(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    fails(monkeypatch, "sweep", SLOW, lambda: not scene.docker)
    scene.docker = False
    scene.time.later(lambda: setattr(scene, "docker", True), hours=5)
    assert scene.run() == "finished"


def test_an_agent_that_had_begun_is_booked_and_its_run_is_made_again(scene: Scene) -> None:
    """What it left could not be moved to its place, so the run is lost. What it used stays
    booked."""

    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        recorded("fix")(plan, use, staging)
        raise OSError(errno.EIO, "Input/output error")

    scene.leaves = {FIRST: left}
    assert scene.run() == "finished"
    assert scene.names()[:2] == [FIRST, FIRST.replace(".a1", ".a2")]
    used_up = allowance.neurons(30_444, 72) * 5
    assert allowance.left(scene.time.now()) == pytest.approx(allowance.NEURONS_A_DAY - used_up)


@pytest.mark.parametrize("minutes", [5, 9])
def test_too_little_room_for_a_run_may_become_enough(scene: Scene, minutes: int) -> None:
    scene.disk = 12.0
    scene.time.later(lambda: setattr(scene, "disk", 50.0), minutes=minutes)
    assert scene.run() == "finished" and len(scene.notices) == 1


def test_a_notice_that_cannot_be_shown_is_no_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", "/nowhere")
    machine.notify("a text")


@pytest.mark.parametrize("bad", ["journal", "page", "stills"])
def test_what_cannot_be_told_does_not_stop_the_work(
    scene: Scene, monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    full = OSError(errno.ENOSPC, "No space left on device")

    def broken(*args: Any, **more: Any) -> None:
        raise full

    if bad == "journal":
        config.LOGS.parent.mkdir(parents=True, exist_ok=True)
        config.LOGS.write_text("a file where the folder should be")
    elif bad == "page":
        monkeypatch.setattr(notes, "_page", broken)
    else:
        monkeypatch.setattr(stills, "_write", broken)
    scene.gone("docker", 5 * MINUTE, timedelta(hours=1))
    assert scene.run() == "finished"
    assert sum("Docker does not answer" in text for text in scene.notices) == 1


# --- A signal ---


@pytest.mark.parametrize(
    ("number", "said"), [(signal.SIGHUP, "window"), (signal.SIGTERM, "shut down")]
)
def test_a_closed_window_and_a_shutdown_are_told_and_kept(
    scene: Scene, number: int, said: str
) -> None:
    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        raise KeyboardInterrupt(number)

    scene.leaves = {ALL[1]: left}
    with pytest.raises(KeyboardInterrupt):
        scene.run()
    assert len(scene.notices) == 1 and said in scene.notices[0]
    assert "uv run tryout run small" in scene.notices[0]
    assert said in status(world.CAMPAIGN) and said in page(24)
    assert "No runner is at work" in status(world.CAMPAIGN)


def test_ctrl_c_is_no_news_but_status_and_the_page_say_so(scene: Scene) -> None:
    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        raise KeyboardInterrupt

    scene.leaves = {ALL[1]: left}
    with pytest.raises(KeyboardInterrupt):
        scene.run()
    assert scene.notices == []
    assert "Ctrl-C" in status(world.CAMPAIGN)
    scene.time.pass_(hours=3)
    assert scene.run() == "finished"
    assert "- 09:20 to 12:20: it was stopped with Ctrl-C." in page(24)


def test_a_second_runner_leaves_the_state_of_the_first_alone(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tryout.campaign import lock

    monkeypatch.setattr(lock, "_PATIENCE_S", 0.1)
    scene.leaves = dict.fromkeys(ALL, FULL_DAY)
    scene.run(until=datetime(2026, 12, 24, 20, 0, tzinfo=UTC))
    before = stills.look(world.CAMPAIGN)
    scene.notices.clear()
    with alone(world.CAMPAIGN), pytest.raises(Refused, match="Another runner"):
        scene.run()
    assert stills.look(world.CAMPAIGN) == before and scene.notices == []


def test_a_change_in_the_middle_ends_it_with_a_notice(scene: Scene) -> None:
    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        recorded("fix")(plan, use, staging)
        scene.memory = 8_000_000_000

    scene.leaves = {FIRST: left}
    with pytest.raises(Refused, match="Docker"):
        scene.run()
    assert len(scene.notices) == 1 and "memory of Docker" in scene.notices[0]
    assert "memory of Docker" in status(world.CAMPAIGN)


def test_the_time_that_the_owner_gave_is_a_reason_too(scene: Scene) -> None:
    assert scene.run(until=scene.time.now() + 55 * MINUTE) == "time"
    assert "in the time that you gave" in status(world.CAMPAIGN)
    assert "No runner is at work" in status(world.CAMPAIGN)


def test_what_docker_cannot_remove_waits_for_a_person_once_nothing_else_is_left(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    def pressed(plan: Plan, use: allowance.Use, staging: Path) -> None:
        raise KeyboardInterrupt

    stuck = ALL[1]
    left = {stuck: [f"volume ws-{stuck}"]}
    monkeypatch.setattr(docker, "rm_by_label", lambda run_id: left.get(run_id, []))
    scene.leaves = {stuck: pressed}
    with pytest.raises(KeyboardInterrupt):
        scene.run()
    # Its job can't be made again, and the others can.
    assert scene.run() == "stopped" and scene.names() == ALL
    assert "What a run left in Docker cannot be removed" in scene.notices[-1]
    left.clear()
    assert scene.run(resume=True) == "finished"
    assert scene.names() == [*ALL, stuck.replace(".a1", ".a2")]


def test_with_room_on_the_disk_an_error_of_the_queue_is_told_as_it_is(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    fails(monkeypatch, "jobs", sqlite3.OperationalError("disk I/O error"), lambda: True)
    with pytest.raises(GaveUp, match="disk I/O error"):
        scene.run()
    assert "the disk is full" not in scene.notices[0]


@pytest.mark.parametrize("kept", [True, False], ids=["kept", "cut off"])
def test_ctrl_c_says_of_a_run_only_what_will_happen_to_it(scene: Scene, kept: bool) -> None:
    """One that is in its folder is graded at the next start, and not made again."""

    def pressed(*_: object) -> None:
        raise KeyboardInterrupt

    if kept:
        scene.grades = {FIRST: pressed}
    else:
        scene.leaves = {FIRST: pressed}
    with pytest.raises(KeyboardInterrupt):
        scene.run()
    assert "Stopped. Go on with" in scene.said[-1]
    assert ("made again" in scene.said[-1]) is not kept
    assert ("whole budget" in scene.said[-1]) is not kept


def test_a_restart_into_the_same_standstill_is_told_again(scene: Scene) -> None:
    """Whoever starts the runner again has not seen whether it gets on."""

    def pressed() -> None:
        raise KeyboardInterrupt

    scene.docker = False
    scene.time.later(pressed, minutes=40)
    with pytest.raises(KeyboardInterrupt):
        scene.run()
    scene.time.pass_(minutes=5)
    scene.time.later(lambda: setattr(scene, "docker", True), hours=30)
    assert scene.run() == "finished"
    told = [at for at, text in zip(scene.heard, scene.notices, strict=True) if DOCKER in text]
    # Once by each runner, after ten minutes, and not again for as long as it lasts.
    assert [f"{at:%H:%M}" for at in told] == ["09:10", "09:55"]


def test_restarts_bring_no_more_than_two_notices_a_day_of_a_crowded_service(scene: Scene) -> None:
    def pressed() -> None:
        raise KeyboardInterrupt

    scene.service = lambda: recorded("no-room")
    for _ in range(36):  # three days with a restart every two hours
        scene.time.later(pressed, hours=2)
        with pytest.raises(KeyboardInterrupt):
            scene.run()
        scene.time.pass_(minutes=1)
    reason = "took no more requests"
    told = [at for at, text in zip(scene.heard, scene.notices, strict=True) if reason in text]
    assert told and max(Counter(at.day for at in told).values()) <= 2
    assert len(scene.notices) <= 25
