"""A full disk ends no campaign, and nor does one with too little room for a run. The runner waits
for as long as it takes, says so once, loses no result, and goes on by itself as soon as there is
room."""

from __future__ import annotations

import errno
import json
import math
import sqlite3
import subprocess
import time
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NoReturn

import pytest

from tests.unit import campaign_world as world
from tests.unit.campaign_world import (
    ALL,
    ANSWERED,
    ERROR,
    NO_CONNECTION,
    FullDisk,
    Left,
    Scene,
    recorded,
    relay_says,
    solved,
)
from tests.unit.test_campaign_loop import used
from tests.unit.test_campaign_sleep import not_made, not_read, nth
from tryout import config, store
from tryout.campaign import loop, machine, run, stills
from tryout.campaign.status import status
from tryout.grade.apply import HarnessVoid
from tryout.queue import db
from tryout.sandbox import allowance, docker
from tryout.schema import Grading, RunRecord
from tryout.spike import Plan

FIRST, SECOND = ALL[:2]
MINUTE = timedelta(minutes=1)
FULL = "the disk is full"
LITTLE = "too little of the disk is free"
A_RUN = allowance.neurons(30_444, 72)


@pytest.fixture
def scene(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Scene:
    return a_scene(tmp_path, monkeypatch)


def a_scene(folder: Path, patch: pytest.MonkeyPatch, **changes: Any) -> Scene:
    found = Scene(folder / "root", folder / "cache", patch.setattr)
    patch.setattr(docker, "by_label", lambda run_id: [])
    patch.setattr(docker, "rm_by_label", lambda run_id: [])
    world.build(folder / "root", world.HOSTED_CONFIG, **changes)
    return found


@pytest.fixture
def disk(scene: Scene, monkeypatch: pytest.MonkeyPatch) -> FullDisk:
    return FullDisk(scene, monkeypatch.setattr)


def full(scene: Scene, free: float = 0.0, **how_long: float) -> None:
    """From now on, for so long."""
    scene.disk = free
    scene.time.later(lambda: setattr(scene, "disk", 90.0), **how_long)


def looks(scene: Scene, seen: list[str], **time: float) -> None:
    """The owner asks how it stands, this long from now."""
    scene.time.later(lambda: seen.append(status(world.CAMPAIGN)), **time)


def here(moment: datetime) -> str:
    return f"{moment.astimezone():%H:%M on %-d %B}"


def page(day: int) -> str:
    folder = config.REPO_ROOT / "campaigns" / world.CAMPAIGN / "days"
    return (folder / f"2026-12-{day}.md").read_text()


def record(run_id: str) -> RunRecord:
    folder = store.run_dir(world.CAMPAIGN, run_id)
    return RunRecord.model_validate_json((folder / "run.json").read_bytes())


def log() -> list[dict[str, Any]]:
    lines = (config.LOGS / f"{world.CAMPAIGN}.jsonl").read_text().splitlines()
    return [json.loads(line) for line in lines]


def done() -> list[tuple[str, str | None]]:
    """What the log says that was done, without the waiting. A job that finds no room for its run is
    taken once more, for the same run, and that may be so until its agent has a folder. The last
    line is left out: if there is no room for it, nobody is left to write it later."""
    left_out, may_come_again = ("failed", "waits", "goes on", "ends"), ("claimed", "agent starts")
    steps = [(line["step"], line["run_id"]) for line in log() if line["step"] not in left_out]
    return [
        step
        for at, step in enumerate(steps)
        if step[0] not in may_come_again or step not in steps[at + 1 :]
    ]


def cost_no_job_a_try() -> None:
    conn = db.init_db(config.QUEUE_DIR / f"{world.CAMPAIGN}.sqlite")
    jobs = [tuple(row) for row in conn.execute("SELECT state, attempts FROM jobs")]
    conn.close()
    assert jobs and set(jobs) == {("done", 1)}


def nothing_was_lost(scene: Scene) -> None:
    """Every run was made once, has its result and is booked with what it used."""
    assert scene.names() == ALL and {record(name).exit for name in ALL} == {"ok"}
    cost_no_job_a_try()
    left = allowance.left(scene.time.now())
    assert left == pytest.approx(allowance.NEURONS_A_DAY - len(ALL) * A_RUN)
    assert not list(config.STAGING.glob("*"))


no_room_is_left = pytest.mark.parametrize(
    ("free", "what"),
    [(0.0, FULL), (0.5, FULL), (19.96, LITTLE)],
    ids=["not a byte", "half a GB", "too little for a run"],
)


@no_room_is_left
def test_no_room_from_the_first_step_on_for_an_hour(
    scene: Scene, disk: FullDisk, free: float, what: str
) -> None:
    began, seen = scene.time.now(), list[str]()
    full(scene, free, hours=1)
    looks(scene, seen, minutes=30)
    assert scene.run() == "finished"
    nothing_was_lost(scene)
    told, finished = scene.notices
    assert 10 * MINUTE <= scene.heard[0] - began <= 11 * MINUTE
    assert what in told and here(began) in told and "20 GB" in told and "Finished" in finished
    # Without a byte and without any file of an earlier start, nobody else can know since when.
    assert what in seen[0].lower() and (here(began) in seen[0] or not free)
    assert "Make room until 20 GB are free" in seen[0]
    assert f"- 09:00 to 10:00: {what}." in page(24)


@pytest.mark.parametrize(
    "place",
    [
        "/.allowance.json", "/new", "/trajectory.jsonl", "/.run.json", "rename /", "/.grading.json",
        "transaction",
    ],
    ids=["booked", "read", "its events", "its record", "moved", "graded", "closed"],
)  # fmt: skip
def test_full_in_the_middle_of_saving_a_run(scene: Scene, disk: FullDisk, place: str) -> None:
    """Its agent has ended, and there is no room for what comes after that."""
    ended: list[datetime] = []

    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        recorded("fix")(plan, use, staging)
        ended.append(scene.time.now())
        looks(scene, seen, minutes=40)

    seen: list[str] = []
    scene.leaves = {FIRST: left}
    disk.fills = lambda write: bool(ended) and place in write
    assert scene.run() == "finished"
    nothing_was_lost(scene)
    # It ended when its agent did, and not when it could be written down.
    assert record(FIRST).ended_at == ended[0]
    assert record(SECOND).started_at - ended[0] == 60 * MINUTE
    assert len(scene.notices) == 2 and FULL in scene.notices[0]
    assert "A runner has been at work" in seen[0]
    assert f"stood still since {here(ended[0])}: {FULL}" in seen[0]
    assert "- 09:10 to 10:10: the disk is full." in page(24)
    # What would be lost otherwise is tried again in its place, every few minutes.
    told_elsewhere = ("/logs/", ".stills.json", "/days")
    tries = [each for each in disk.refused if not any(name in each for name in told_elsewhere)]
    assert len(tries) == (1 if place in ("/.grading.json", "transaction") else 13)
    assert scene.told("The disk is full. Make room until 20 GB are free")


@no_room_is_left
def test_no_room_for_ever_is_waited_for_and_told_sparingly(
    scene: Scene, disk: FullDisk, free: float, what: str
) -> None:
    def pressed() -> NoReturn:
        raise KeyboardInterrupt

    began, seen = scene.time.now(), list[str]()
    scene.time.later(lambda: setattr(scene, "disk", free), minutes=15)  # in the second run
    looks(scene, seen, days=9)
    scene.time.later(pressed, days=10)
    with pytest.raises(KeyboardInterrupt):
        scene.run()
    assert scene.time.now() - began == timedelta(days=10), "it was still waiting"
    a_day = Counter(at.date() for at in scene.heard)
    assert max(a_day.values()) <= 2 and what in scene.notices[0]
    assert "A runner has been at work" in seen[0] and what in seen[0]
    assert here(began + 20 * MINUTE) in seen[0]
    scene.disk = 90.0
    assert scene.run() == "finished"
    cost_no_job_a_try()


@pytest.mark.parametrize("part", range(3))
def test_full_at_any_write_for_an_hour(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, part: int
) -> None:
    """From each write of a campaign of one job on, one after the other. Only a run whose sandbox
    can write no more is made again."""

    def play(folder: Path, number: int | None) -> tuple[Scene, list[str], list[Any]]:
        with monkeypatch.context() as patch:
            scene = a_scene(folder, patch, samples=1, task_ids=[FIRST.partition(".")[0]])
            disk = FullDisk(scene, patch.setattr)
            disk.fills = lambda write: len(disk.writes) + 1 == number
            assert scene.run() == "finished"
            writes = list(disk.writes)
            scene.disk, disk.fills = 90.0, None  # for whoever looks at what came of it
            cost_no_job_a_try()
            assert not list(config.STAGING.glob("*"))
            return scene, writes, done()

    calm, writes, steps = play(tmp_path / "calm", None)
    assert calm.names() == [FIRST] and len(writes) > 50
    for number in range(1, len(writes) + 1)[part::3]:
        write = writes[number - 1].replace(str(tmp_path), "")
        scene, _, now = play(tmp_path / str(number), number)
        if write.startswith("sandbox"):
            assert scene.names() == [FIRST, nth(2)], (number, write)
        else:
            assert scene.names() == [FIRST] and now == steps, (number, write)
        assert sum(FULL in text for text in scene.notices) <= 1, (number, write)


# --- What fails, and what it is told as ---


def step_fails(
    patch: pytest.MonkeyPatch, module: Any, name: str, error: Exception, when: Any
) -> list[datetime]:
    """Returns when it was tried in vain."""
    works, tries = getattr(module, name), list[datetime]()

    def call(*args: Any, **more: Any) -> Any:
        if when():
            tries.append(loop.clock.now())
            raise error
        return works(*args, **more)

    patch.setattr(module, name, call)
    return tries


@pytest.mark.parametrize(
    "error",
    [
        # What SQLite said when the disk of a real computer was full.
        sqlite3.OperationalError("disk I/O error"),
        subprocess.CalledProcessError(1, ["docker", "ps"], stderr=b"cannot write\n"),
        ZeroDivisionError("a mistake"),
    ],
    ids=["queue", "docker", "a mistake"],
)
def test_whatever_fails_on_a_full_disk_is_told_as_that_and_not_as_what_it_looks_like(
    scene: Scene, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    tries: list[datetime] = []

    def filled() -> bool:
        if not tries:  # in the middle of this step
            full(scene, 0.3, hours=3)
        return scene.disk < 1

    tries = step_fails(monkeypatch, db, "enqueue", error, filled)
    assert scene.run() == "finished"
    nothing_was_lost(scene)
    told, _ = scene.notices
    assert FULL in told and "Make room until 20 GB are free" in told and "goes on by itself" in told
    assert not any(word in told for word in ("Docker", "I/O", "mistake"))
    # The words of the error are in the log, for whoever looks into it.
    [failed] = [line["detail"] for line in log() if line["step"] == "failed"]
    assert type(error).__name__ in failed


def no_room(code: int) -> OSError:
    return OSError(code, "no more")


def queue_full() -> sqlite3.OperationalError:
    """As SQLite raises it, which nobody else can."""
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("PRAGMA max_page_count = 2")
        try:
            conn.execute("CREATE TABLE a (b)")
            conn.execute("INSERT INTO a VALUES (zeroblob(100000))")
        except sqlite3.OperationalError as error:
            return error
    raise AssertionError("it had room")


@pytest.mark.parametrize(
    ("module", "name", "error"),
    [
        (db, "claim_next", queue_full()),
        # The job is taken already, and would lose a run if all began anew.
        (loop, "_never_booked", no_room(errno.EDQUOT)),
        # After others that work, which is no sign of room.
        (allowance, "book", no_room(errno.EDQUOT)),
        (allowance, "book", no_room(errno.ENOSPC)),
    ],
    ids=["queue", "a job is taken", "quota", "file"],
)
def test_a_quota_is_waited_out_too_though_the_disk_shows_a_lot_of_room(
    scene: Scene, monkeypatch: pytest.MonkeyPatch, module: Any, name: str, error: Exception
) -> None:
    began, seen = scene.time.now(), list[str]()
    over = began + timedelta(hours=8)
    tries = step_fails(monkeypatch, module, name, error, lambda: scene.time.now() < over)
    looks(scene, seen, hours=7)
    looks(scene, seen, hours=8, minutes=8)
    assert scene.run() == "finished"
    nothing_was_lost(scene)
    assert len(scene.notices) == 2 and FULL in scene.notices[0]
    assert f"stood still since {here(began)}: {FULL}" in seen[0]
    assert "Now: click-1" in seen[1] and FULL not in seen[1], "an agent is at work again"
    assert 90 < len(tries) < 100 and scene.time.now() - over < timedelta(hours=1)
    assert scene.told("The disk is full. Make room")


# --- Runs that it spoils ---


def dip(scene: Scene, left: Left) -> Left:
    """Another program takes the disk for some minutes of the run. If the agent was at work then,
    ``meta.json`` says so."""

    def then(plan: Plan, use: allowance.Use, staging: Path) -> None:
        scene.disk = 0.2
        scene.time.pass_(minutes=2)
        scene.disk = 90.0
        scene.time.pass_(minutes=2)
        left(plan, use, staging)

    return then


def quota(plan: Plan, use: allowance.Use, staging: Path) -> None:
    use.tokens = (30_444, 72)
    raise no_room(errno.EDQUOT)


UNSAVED = "output_not_saved: the agent's output could not be written to this computer's disk"
LOST: dict[str, Left] = {
    "its output was not saved": recorded("fix", void_reason=UNSAVED),
    "docker went away": recorded("fix", void_reason="proxy_not_stopped: it did not answer"),
    "the relay was gone": recorded("fix", void_reason="relay_log_incomplete: a line is damaged"),
    "it never had a model": relay_says(NO_CONNECTION, exit=1),
    "it could not begin": relay_says(exit=1),
    "its commands failed": relay_says(ANSWERED, exit=1),
    "it gave up without a word": recorded("fix", disk_full=True),
    "its time was up": recorded("out-of-time"),
    "its model was gone": relay_says(ANSWERED, ERROR, exit=1),
    "it could not be made": not_made,
    "it could not be read": not_read,
}


@pytest.mark.parametrize("left", LOST.values(), ids=LOST)
def test_a_run_that_a_full_disk_spoiled_is_made_again_at_once(scene: Scene, left: Left) -> None:
    scene.leaves = {FIRST: dip(scene, left)}
    assert scene.run() == "finished"
    first = record(FIRST)
    assert first.exit == "harness_error" and first.given_back is None and FIRST not in scene.graded
    assert first.harness_reason == "disk_full: this computer's disk was full during the run"
    assert record(nth(2)).started_at == first.ended_at
    assert scene.told("lost to a full disk") and "lost to a full disk" in page(24)
    cost_no_job_a_try()
    assert not any(FULL in text for text in scene.notices), "it has room again, and one is no news"


@pytest.mark.parametrize("shown", [True, False], ids=["seen on the disk", "a quota"])
def test_such_runs_stop_nothing_however_many_there_are_and_each_row_is_told_once(
    scene: Scene, shown: bool
) -> None:
    """Twelve of one job are more than it can have, and three of our own faults would stop it. The
    other jobs come after three of them, so there are two rows: three, and then nine."""
    lost = [dip(scene, left) for left in LOST.values()]
    if not shown:
        lost = [recorded("fix", void_reason=UNSAVED, disk_full=True), quota]
    scene.leaves = {nth(n): lost[n % len(lost)] for n in range(1, 13)}
    assert scene.run() == "finished"
    assert scene.jobs()[nth(13)] == "done" and record(nth(13)).exit == "ok"
    cost_no_job_a_try()
    first, *more = [at for at, text in zip(scene.heard, scene.notices, strict=True) if FULL in text]
    assert record(nth(1)).ended_at + 10 * MINUTE < first <= record(nth(3)).ended_at
    # The second row comes after runs that had room, so it is news, if it lasts for more than ten
    # minutes from its first lost run on. The one with a quota lasts for ten and no more.
    second = [record(nth(5 if shown else 6)).ended_at]
    assert record(nth(12)).ended_at - record(nth(11)).ended_at == (14 if shown else 10) * MINUTE
    # With its longer runs, the second row is broken by the wait for another day. So it is news once
    # more, after that.
    assert more == second + ([record(nth(12)).ended_at] if shown else [])


def test_a_sleep_while_it_waits_for_room_is_none_of_the_run(scene: Scene, disk: FullDisk) -> None:
    """The agent had ended before that, and what went wrong did so for another reason."""
    ended: list[datetime] = []

    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        recorded("fix", void_reason="proxy_not_stopped: it did not answer")(plan, use, staging)
        ended.append(scene.time.now())
        scene.time.later(lambda: scene.time.close_lid(hours=3), minutes=20)

    scene.leaves = {FIRST: left}
    disk.fills = lambda write: bool(ended) and "/new" in write
    assert scene.run() == "finished"
    assert record(FIRST).harness_reason == "proxy_not_stopped: it did not answer"
    assert record(FIRST).ended_at == ended[0]


def test_an_agent_that_had_ended_before_the_disk_was_full_has_its_result(scene: Scene) -> None:
    """And so has one that went over a limit, which is its own doing at any time."""
    over = "workspace_over_cap: the workspace held more than 2 GiB"
    scene.leaves = {
        FIRST: dip(scene, recorded("fix")),
        SECOND: dip(scene, recorded("fix", void_reason=over, disk_full=True)),
    }
    assert scene.run() == "finished" and scene.names() == ALL
    assert [record(name).exit for name in ALL[:3]] == ["ok", "over_limit", "ok"]


def test_a_key_that_was_left_is_gone_before_anything_waits_for_room(
    scene: Scene, disk: FullDisk, monkeypatch: pytest.MonkeyPatch
) -> None:
    ended: list[datetime] = []
    kept: list[Path] = []

    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        recorded("fix")(plan, use, staging)
        ended.append(scene.time.now())
        scene.time.later(lambda: kept.extend(staging.iterdir()), minutes=40)

    scene.leaves = {FIRST: left}
    monkeypatch.setattr(run, "_clear", lambda folder, known: False)
    disk.fills = lambda write: bool(ended) and "/.run.json" in write
    assert scene.run() == "stopped" and scene.names() == [FIRST]
    assert kept == [] and scene.time.now() - ended[0] == 60 * MINUTE
    assert [path.name for path in store.run_dir(world.CAMPAIGN, FIRST).iterdir()] == ["run.json"]
    assert "there was a key" in status(world.CAMPAIGN)


@pytest.mark.parametrize("what", ["a verdict", "no verdict", "an error"])
def test_a_grading_on_a_full_disk_counts_for_nothing_and_comes_again(
    scene: Scene, what: str
) -> None:
    """Tests fail then that would not have. Otherwise the third error in a row stops the lane."""
    tries: list[datetime] = []

    def grades(found: RunRecord) -> Grading:
        tries.append(scene.time.now())
        if len(tries) > 5:
            return solved(found)
        full(scene, 0.4, minutes=50)
        scene.time.pass_(minutes=1)
        if what == "no verdict":
            raise HarnessVoid("the disk")
        if what == "an error":
            raise subprocess.CalledProcessError(1, ["docker", "run"])
        return solved(found).model_copy(update={"failure_mode": "tests_hung"})

    scene.grades = {FIRST: grades}
    assert scene.run() == "finished"
    nothing_was_lost(scene)
    graded = (store.run_dir(world.CAMPAIGN, FIRST) / "grading.json").read_bytes()
    assert Grading.model_validate_json(graded).failure_mode == "resolved"
    assert len(tries) == 6 and tries[1] - tries[0] == 50 * MINUTE


def test_docker_that_removes_nothing_on_a_full_disk_stops_no_lane(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its last job can't be made again before that. With room on the disk this waits for a person,
    as it doesn't pass by itself."""
    scene.leaves = {ALL[-1]: lambda *_: pressed()}
    with pytest.raises(KeyboardInterrupt):
        scene.run()
    claims, asked = db.claim_next, list[datetime]()

    def claim(*args: Any) -> Any:
        if not asked:  # the runner has just seen that there is room for a run
            full(scene, hours=1)
        asked.append(scene.time.now())
        return claims(*args)

    monkeypatch.setattr(db, "claim_next", claim)
    monkeypatch.setattr(
        docker, "rm_by_label", lambda _: [] if asked and scene.disk > 1 else ["a volume"]
    )
    scene.leaves = {}
    assert scene.run() == "finished" and asked[1] - asked[0] == 60 * MINUTE
    assert scene.names() == [*ALL, f"{ALL[-1][:-1]}2"]


# --- Until there is room ---


def test_whoever_makes_room_bit_by_bit_is_waited_for(scene: Scene) -> None:
    """The notice says that the campaign goes on by itself once 20 GB are free."""
    seen: list[str] = []
    scene.time.later(lambda: setattr(scene, "disk", 0.0), minutes=15)  # in the second run
    for hours, free in ((2, 5.0), (4, 0.7), (6, 19.0), (8, 21.0)):
        scene.time.later(lambda free=free: setattr(scene, "disk", free), hours=hours)
    looks(scene, seen, hours=7)
    assert scene.run() == "finished"
    cost_no_job_a_try()
    assert FULL in seen[0] and "until 20 GB are free" in seen[0]
    assert sum(FULL in text for text in scene.notices) == 1 and len(scene.notices) == 2
    # It is one standstill, and nobody hears that it goes on before it does.
    assert "- 09:20 to 17:00: the disk is full." in page(24)
    assert scene.told("The disk is full.") and scene.told("The campaign goes on.")


def test_a_disk_that_fills_slowly_is_told_as_what_it_is(scene: Scene) -> None:
    """Too little room for a run comes first. And ``status`` says how far the owner is with it."""
    seen: list[str] = []
    scene.disk = 19.96  # which is not yet 20
    for hours, free in ((2, 0.4), (4, 5.0), (6, 90.0)):
        looks(scene, seen, hours=hours - 1)
        scene.time.later(lambda free=free: setattr(scene, "disk", free), hours=hours)
    assert scene.run() == "finished"
    nothing_was_lost(scene)
    first, second, finished = scene.notices
    assert LITTLE in first and FULL in second and "Finished" in finished
    assert "- 09:00 to 11:00: too little of the disk is free." in page(24)
    assert "- 11:00 to 15:00: the disk is full." in page(24)
    for said, what, free in zip(seen, (LITTLE, FULL, FULL), ("19.9", "0.4", "5"), strict=True):
        assert what in said and "until 20 GB are free" in said and f"Free now: {free} GB." in said


@pytest.mark.parametrize("minutes", [3, 10])
@pytest.mark.parametrize(("free", "what"), [(0.4, FULL), (19.5, LITTLE)])
def test_room_that_comes_and_goes_with_every_run_is_told_twice_a_day_at_most(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, free: float, what: str, minutes: int
) -> None:
    """However short the runs are, between which there is too little."""
    scene = a_scene(tmp_path, monkeypatch, samples=6)  # twelve jobs, and four have room in a day
    scene.minutes = minutes

    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        used(250_000, 8_000)(plan, use, staging)
        full(scene, free, hours=1)

    scene.service = lambda: left
    assert scene.run() == "finished"
    told = [at for at, text in zip(scene.heard, scene.notices, strict=True) if what in text]
    # Each day anew: nobody has to remember what was said the day before.
    assert Counter(at.day for at in told) == {24: 2, 25: 2, 26: 2}
    # The page has all of them. With so little between them, they are one.
    assert page(25).count(what) == (4 if minutes == 10 else 1)


def test_a_third_want_of_room_on_one_day_is_told_on_the_next(scene: Scene) -> None:
    """Or it could last for days without a word."""
    hours, ended = [72, 1, 1], list[datetime]()

    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        recorded("fix")(plan, use, staging)
        ended.append(scene.time.now())
        if hours:
            full(scene, 19.5, hours=hours.pop())

    scene.service = lambda: left
    assert scene.run() == "finished"
    cost_no_job_a_try()
    told = [at for at, text in zip(scene.heard, scene.notices, strict=True) if LITTLE in text]
    assert [at.day for at in told] == [24, 24, 25] and (told[2].hour, told[2].minute) == (0, 0)
    assert here(ended[2]) in scene.notices[2]


def test_what_was_told_before_the_lock_was_there_is_told_again_if_it_comes_back(
    scene: Scene, disk: FullDisk
) -> None:
    """The last runner was cut off on a full disk, and somebody has removed its lock. So this one
    waits for room for a new one, and tells that before it knows what the last one told."""

    def fills(found: RunRecord) -> Grading:
        scene.disk, scene.grades = 0.0, {}
        scene.time.later(power_fails, minutes=30)
        return solved(found)

    def power_fails() -> None:
        raise SystemExit(9)

    scene.time.at = datetime(2026, 12, 24, 23, 0, tzinfo=UTC)
    scene.grades = {FIRST: fills}
    with pytest.raises(SystemExit):
        scene.run()
    (config.CACHE / "runner.lock").unlink()
    scene.time.at = datetime(2026, 12, 25, 0, 10, tzinfo=UTC)
    scene.time.later(lambda: setattr(scene, "disk", 90.0), minutes=15)
    # As soon as it has the lock, the disk is full once more, for an hour.
    disk.fills = lambda write: "stills" in write
    assert scene.run() == "finished"
    told = [at for at, text in zip(scene.heard, scene.notices, strict=True) if FULL in text]
    assert [f"{at:%d %H:%M}" for at in told] == ["24 23:20", "25 00:20", "25 00:35"]
    assert scene.names() == ALL
    cost_no_job_a_try()


def test_a_quota_shows_no_room_that_would_seem_to_be_enough(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []
    over = scene.time.now() + timedelta(hours=2)
    step_fails(monkeypatch, db, "claim_next", queue_full(), lambda: scene.time.now() < over)
    looks(scene, seen, hours=1)
    assert scene.run() == "finished"
    assert FULL in seen[0] and "Free now" not in seen[0]


def test_the_time_that_the_owner_gave_is_up_on_a_full_disk_too(
    scene: Scene, disk: FullDisk
) -> None:
    until = scene.time.now() + 90 * MINUTE
    disk.fills = lambda write: "/days" in write  # the first run is settled
    assert scene.run(until=until) == "time" and scene.names() == [FIRST]
    assert scene.disk == 0 and scene.time.now() < until
    assert "in the time that you gave" in status(world.CAMPAIGN)
    scene.disk = 90.0
    assert scene.run() == "finished"
    nothing_was_lost(scene)


def test_and_so_it_is_with_too_little_room_for_a_run(scene: Scene) -> None:
    until = scene.time.now() + 90 * MINUTE
    scene.time.later(lambda: setattr(scene, "disk", 12.0), minutes=5)  # in the first run
    assert scene.run(until=until) == "time" and scene.names() == [FIRST]
    assert "in the time that you gave" in status(world.CAMPAIGN)
    scene.disk = 90.0
    assert scene.run() == "finished"
    nothing_was_lost(scene)


def test_a_run_that_waits_for_room_is_kept_though_that_time_is_up(
    scene: Scene, disk: FullDisk
) -> None:
    """It would be lost otherwise. No other one begins."""
    until = scene.time.now() + 55 * MINUTE
    disk.fills = lambda write: "/.run.json" in write  # from the tenth minute on, for an hour
    assert scene.run(until=until) == "time" and scene.names() == [FIRST] == scene.graded
    assert scene.time.now() > until
    assert scene.run() == "finished"
    nothing_was_lost(scene)


# --- What is said of it ---


def test_status_says_what_it_can_if_the_queue_cannot_be_opened(
    scene: Scene, disk: FullDisk
) -> None:
    """No runner has it open, and SQLite would have to make a file for it."""
    scene.leaves = {SECOND: lambda *_: pressed()}
    with pytest.raises(KeyboardInterrupt):
        scene.run()
    (config.QUEUE_DIR / f"{world.CAMPAIGN}.sqlite-shm").unlink(missing_ok=True)
    scene.disk = 0.0
    said = status(world.CAMPAIGN)
    assert "can't be read now" in said and "unable to open database file" in said
    assert "The disk is full. Make room until 20 GB are free." in said
    assert "No runner is at work" in said and "Go on with `uv run tryout run small`" in said


def pressed() -> NoReturn:
    raise KeyboardInterrupt


def test_a_standstill_that_could_not_be_saved_is_saved_as_soon_as_it_can_be(
    scene: Scene, disk: FullDisk
) -> None:
    """The disk is still too full for a run then, and it goes on standing still."""
    kept = stills.Stills(world.CAMPAIGN, str, lambda day: None)
    kept.read()
    scene.disk = 0.0
    kept.begin(FULL)
    assert stills.look(world.CAMPAIGN).stills == []
    scene.disk = 5.0
    kept.tick()
    assert [still.reason for still in stills.look(world.CAMPAIGN).stills] == [FULL]


def test_what_could_not_be_logged_is_logged_later(scene: Scene, disk: FullDisk) -> None:
    began = scene.time.now()
    disk.fills = lambda write: "transaction" in write and "click-1" in "".join(scene.said)
    assert scene.run() == "finished"
    lines = [(line["step"], datetime.fromisoformat(line["ts"])) for line in log()]
    assert [at for _, at in lines] == sorted(at for _, at in lines)
    failed = [step for step, _ in lines].index("failed")
    assert [step for step, _ in lines[failed : failed + 3]] == ["failed", "waits", "goes on"]
    # Each with its own time, and not the time when there was room.
    assert lines[failed][1] == lines[failed + 1][1] == lines[failed + 2][1] - 60 * MINUTE
    assert lines[failed][1] < began + 30 * MINUTE


def test_an_outage_is_told_once_though_the_pause_cannot_be_written(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    down = relay_says(NO_CONNECTION, exit=1)
    scene.leaves = {nth(n): down for n in (1, 2, 3)}
    until: list[datetime] = []

    def third() -> bool:
        if len(scene.names()) == 3 and not until:
            until.append(scene.time.now() + 90 * MINUTE)
        return bool(until) and scene.time.now() < until[0]

    tries = step_fails(monkeypatch, db, "pause_lane", queue_full(), third)
    assert scene.run() == "finished" and len(tries) > 10
    assert sum("answered none of 3 runs" in text for text in scene.notices) == 1


def test_a_disk_that_was_full_for_a_moment_is_noticed(monkeypatch: pytest.MonkeyPatch) -> None:
    """By the time that somebody asks why a run failed, there is room again."""
    free = [50.0]
    monkeypatch.setattr(machine, "disk_free_gb", lambda: free[0])
    monkeypatch.setattr(machine, "_last_full", -math.inf)
    monkeypatch.setattr(machine, "_LOOK_S", 0.01)
    before = time.monotonic()
    with machine.disk_watched():
        time.sleep(0.1)
        assert not machine.disk_was_full(before)
        free[0] = 0.2
        while machine._last_full < before and time.monotonic() < before + 30:
            time.sleep(0.01)
        free[0] = 50.0
    after = time.monotonic()
    assert machine.disk_was_full(before) and not machine.disk_was_full(after)
