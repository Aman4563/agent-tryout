"""The runner is killed in every state that a job and a campaign can be in, and started again.

Nothing can prepare for SIGKILL, so it stands for all the rest: a crash, a restart, no power. The
runner is a process of its own here, with a stand-in for docker. After the last start every job has
its result, no agent has run that did not have to, and nothing of a dead run is left."""

from __future__ import annotations

import json
import os
import signal
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import count
from pathlib import Path
from typing import Any, NoReturn

import pytest

from tests.unit import campaign_world as world
from tests.unit.campaign_world import NO_CONNECTION, Scene, recorded, rejected, relay_says
from tests.unit.gitutil import commit_all
from tests.unit.trees import tar_of
from tryout import config
from tryout.campaign import clock, loop, machine, manifest, stills
from tryout.queue import db
from tryout.sandbox import allowance, collect
from tryout.spike import DIFF, Plan

START = datetime(2026, 12, 24, 9, 0, tzinfo=UTC)
FIRST, SECOND = "click-1.hosted.s1.a1", "click-2.hosted.s1.a1"
AGAIN = "click-1.hosted.s1.a2"
Prepare = Callable[[Scene], None]


def die() -> NoReturn:
    os.kill(os.getpid(), signal.SIGKILL)
    raise AssertionError("still alive")


def dies(when: str, place: Any, name: str, nth: int = 1) -> Prepare:
    """Be killed before or after the ``nth`` call of a function."""

    def prepare(scene: Scene) -> None:
        real, calls = getattr(place, name), count(1)

        def called(*args: Any, **more: Any) -> Any:
            if next(calls) != nth:
                return real(*args, **more)
            if when == "after":
                real(*args, **more)
            die()

        setattr(place, name, called)

    return prepare


def leaves(**names: str) -> Prepare:
    """What the first and the second run leave."""

    def prepare(scene: Scene) -> None:
        for run_id, name in ((FIRST, names.get("first")), (SECOND, names.get("second"))):
            if name is not None:
                scene.leaves[run_id] = recorded(name)

    return prepare


@dataclass
class World:
    path: Path
    at: datetime = START

    def start(self, *prepare: Prepare, **how: Any) -> dict[str, Any] | None:
        """One runner, as a process of its own. What it made and said, or None if it was killed."""
        report = self.path / "report.json"
        report.unlink(missing_ok=True)
        child = os.fork()
        if child == 0:
            try:
                self._run(report, prepare, how)
            finally:
                os._exit(0)
        _, status = os.waitpid(child, 0)
        if os.WIFSIGNALED(status):
            assert os.WTERMSIG(status) == signal.SIGKILL and not report.exists()
            return None
        told: dict[str, Any] = json.loads(report.read_text())
        assert "error" not in told, told["error"]
        self.at = datetime.fromisoformat(told["at"])
        return told

    def _run(self, report: Path, prepare: tuple[Prepare, ...], how: dict[str, Any]) -> None:
        import traceback

        told: dict[str, Any] = {}
        try:
            os.environ["PATH"] = f"{self.path / 'bin'}{os.pathsep}{os.environ['PATH']}"
            os.environ["STAND_IN_STATE"] = str(self.path / "docker")
            scene = Scene(self.path / "root", self.path / "cache", start=self.at)
            scene.containers = True
            for each in prepare:
                each(scene)
            told["end"] = scene.run(**how)
            told |= {"made": scene.names(), "graded": scene.graded, "said": scene.said}
            told["notices"] = scene.notices
            told["at"] = scene.time.now().isoformat()
        except BaseException:
            told["error"] = traceback.format_exc()
        report.write_text(json.dumps(told))

    def agents(self) -> list[str]:
        """Every run whose agent was started, by any runner."""
        log = self.path / "cache" / "logs" / f"{world.CAMPAIGN}.jsonl"
        lines = [json.loads(line) for line in log.read_text().splitlines()]
        return [line["run_id"] for line in lines if line["step"] == "agent starts"]

    def folders(self) -> dict[str, set[str]]:
        runs = self.path / "root" / "runs" / world.CAMPAIGN
        kept = sorted(runs.iterdir()) if runs.is_dir() else []
        return {folder.name: {path.name for path in folder.iterdir()} for folder in kept}

    def record(self, run_id: str) -> dict[str, Any]:
        folder = self.path / "root" / "runs" / world.CAMPAIGN / run_id
        found: dict[str, Any] = json.loads((folder / "run.json").read_text())
        return found

    def check(self, *runs: str, not_graded: tuple[str, ...] = ()) -> None:
        """It is finished: these runs are kept, all but ``not_graded`` with a result, every job
        is done, and nothing else is left of anything."""
        folders = self.folders()
        assert set(folders) == set(runs)
        assert all("run.json" in files for files in folders.values())
        ungraded = {name for name, files in folders.items() if "grading.json" not in files}
        assert ungraded == set(not_graded)
        assert self.left() == []
        conn = db.init_db(self.path / "cache" / "queue" / f"{world.CAMPAIGN}.sqlite")
        states = [row["state"] for row in conn.execute("SELECT state FROM jobs")]
        conn.close()
        assert states == ["done", "done"]

    def left(self) -> list[str]:
        """What runs left in docker and in the places where they are made."""
        cache = self.path / "cache"
        places = [(self.path / "docker", "* *"), (cache / "staging", "*"), (cache / "runs", "*")]
        return sorted(path.name for place, what in places for path in place.glob(what))


@pytest.fixture
def small(tmp_path: Path) -> World:
    """Two tasks, one pass."""
    world.build(tmp_path / "root", world.HOSTED_CONFIG, samples=1)
    (tmp_path / "docker").mkdir()
    (tmp_path / "bin").mkdir()
    stand_in = Path(__file__).with_name("stand_in_docker.py")
    docker = tmp_path / "bin" / "docker"
    docker.write_text(f'#!/bin/sh\nexec "{sys.executable}" -S "{stand_in}" "$@"\n')
    docker.chmod(0o755)
    return World(tmp_path)


# --- A job ---


@pytest.mark.parametrize(
    "crash",
    [
        dies("before", manifest, "keep"),
        dies("after", manifest, "keep"),
        dies("after", db, "enqueue"),
        dies("before", db, "claim_next"),
    ],
    ids=["no manifest", "not queued", "queued", "waiting"],
)
def test_killed_before_a_run_nothing_is_lost(small: World, crash: Prepare) -> None:
    """The campaign has not started, or has, or its job waits."""
    assert small.start(crash) is None
    told = small.start()
    assert told is not None and told["end"] == "finished"
    assert told["made"] == small.agents() == [FIRST, SECOND]
    small.check(FIRST, SECOND)


def in_the_middle(scene: Scene) -> None:
    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        (staging / "native.ndjson").write_text(world.HOSTED["api_token"])  # not cleared yet
        die()

    scene.leaves[FIRST] = left


@pytest.mark.parametrize(
    ("crash", "begun"),
    [
        (dies("after", db, "claim_next"), False),
        (in_the_middle, True),
        (dies("before", os, "rename"), True),
    ],
    ids=["claimed", "at work", "not moved to its place"],
)
def test_killed_at_work_all_of_it_is_removed_and_the_job_waits_again(
    small: World, crash: Prepare, begun: bool
) -> None:
    assert small.start(crash) is None
    assert small.folders() == {}
    told = small.start()
    assert told is not None and told["end"] == "finished"
    assert any(f"{FIRST} was cut off in the middle" in text for text in told["said"])
    # Its name is not used again, and only a run that had begun has cost anything.
    assert small.agents() == [*([FIRST] if begun else []), AGAIN, SECOND]
    small.check(AGAIN, SECOND)


def test_what_a_dead_run_left_is_removed_even_if_no_run_follows(small: World) -> None:
    """Its output may still hold a key, and its containers cost memory."""
    assert small.start(in_the_middle) is None
    assert any(FIRST in name for name in small.left())
    told = small.start(until=START)
    assert told is not None and (told["end"], told["made"]) == ("time", [])
    assert small.left() == []


def test_what_a_dead_run_booked_stays_booked(small: World) -> None:
    """Nobody knows how much of it was used."""
    assert small.start(in_the_middle) is None
    assert small.start(dies("before", db, "finish")) is None
    bookings = json.loads((small.path / "cache" / "allowance.json").read_text())
    assert bookings[FIRST]["end"] is None
    assert bookings[FIRST]["cost"] == pytest.approx(allowance.neurons(750_000, 24_000))
    assert bookings[AGAIN]["cost"] == pytest.approx(allowance.neurons(30_444, 72))
    # So the third run of the day has no room, and waits for the next one.
    told = small.start()
    assert told is not None and any("allowance is used up" in text for text in told["said"])
    assert small.at.day == 25


def in_the_grading(scene: Scene) -> None:
    scene.grades[FIRST] = lambda run: die()


@pytest.mark.parametrize(
    "crash",
    [dies("after", loop, "make"), in_the_grading],
    ids=["kept", "in the grading"],
)
def test_killed_before_its_result_a_kept_run_is_graded_and_not_made_again(
    small: World, crash: Prepare
) -> None:
    assert small.start(crash) is None
    assert "grading.json" not in small.folders()[FIRST]
    told = small.start()
    assert told is not None and told["graded"] == [FIRST, SECOND]
    assert small.agents() == [FIRST, SECOND]
    small.check(FIRST, SECOND)


def test_killed_with_its_result_a_run_only_closes_its_job(small: World) -> None:
    assert small.start(dies("after", loop, "grade_kept")) is None
    assert "grading.json" in small.folders()[FIRST]
    told = small.start()
    assert told is not None and told["graded"] == [SECOND] and told["made"] == [SECOND]
    small.check(FIRST, SECOND)


def test_killed_after_a_job_was_closed_the_next_one_comes(small: World) -> None:
    assert small.start(dies("after", db, "finish")) is None
    told = small.start()
    assert told is not None and told["graded"] == told["made"] == [SECOND]
    small.check(FIRST, SECOND)


def test_killed_while_a_job_is_given_up_it_is_written_down_once(small: World) -> None:
    limits = small.path / "root" / "limits.yaml"
    before = limits.read_text()
    limits.write_text(before.replace("max_runs: 10", "max_runs: 1"))
    assert limits.read_text() != before
    commit_all(small.path / "root", "one run for each job")

    def a_fault_of_ours(scene: Scene) -> None:
        scene.leaves[FIRST] = recorded("fix", void_reason="proxy_not_stopped: it did not answer")

    assert small.start(a_fault_of_ours, dies("after", db, "_record_drop")) is None
    told = small.start()
    assert told is not None and told["end"] == "finished"
    drops = small.path / "root" / "campaigns" / world.CAMPAIGN / "drops.jsonl"
    [line] = [json.loads(line) for line in drops.read_text().splitlines()]
    assert line["task_id"] == "click-1"


# --- What a run that has no result leads to ---


@pytest.mark.parametrize(
    "crash",
    [dies("after", loop, "make"), dies("after", db, "pause_lane"), dies("after", db, "finish")],
    ids=["kept", "paused", "closed"],
)
def test_killed_when_the_day_is_used_up_the_next_start_waits_as_well(
    small: World, crash: Prepare
) -> None:
    assert small.start(leaves(first="allowance"), crash) is None
    told = small.start()
    assert told is not None and told["end"] == "finished"
    assert small.at >= datetime(2026, 12, 25, 0, 5, tzinfo=UTC)
    assert any("allowance is used up" in text for text in told["said"])
    assert small.agents() == [FIRST, AGAIN, SECOND]
    small.check(FIRST, AGAIN, SECOND, not_graded=(FIRST,))


@pytest.mark.parametrize(
    "crash",
    [dies("after", loop, "make"), dies("after", db, "halt_lane"), dies("after", db, "finish")],
    ids=["kept", "stopped", "closed"],
)
@pytest.mark.parametrize("refused", ["the key", "the model"])
def test_killed_when_a_person_is_needed_no_start_goes_on_without_one(
    small: World, crash: Prepare, refused: str
) -> None:
    left = {"the key": leaves(first="refused-key"), "the model": plays(rejected(404))}[refused]
    assert small.start(left, crash) is None
    for _ in range(2):
        told = small.start()
        assert told is not None and (told["end"], told["made"]) == ("stopped", [])
        look = {"the key": "uv run tryout secrets cloudflare", "the model": "the model's name"}
        assert look[refused] in told["said"][-1]
    told = small.start(resume=True)
    assert told is not None and told["end"] == "finished"
    small.check(FIRST, AGAIN, SECOND, not_graded=(FIRST,))


def plays(*entries: dict[str, Any]) -> Prepare:
    """What the relay of the first run has seen."""

    def prepare(scene: Scene) -> None:
        scene.leaves[FIRST] = relay_says(*entries)

    return prepare


@pytest.mark.parametrize(
    "crash",
    [
        dies("after", loop, "make"),
        dies("after", loop, "_correct"),
        dies("after", db, "pause_lane"),
        dies("after", db, "finish"),
    ],
    ids=["kept", "booked less", "paused", "closed"],
)
def test_killed_in_an_outage_the_next_start_waits_just_as_long(
    small: World, crash: Prepare
) -> None:
    assert small.start(plays(NO_CONNECTION), crash) is None
    assert small.start(plays(NO_CONNECTION), until=START) is not None
    small.at = START + timedelta(minutes=25)
    told = small.start()
    assert told is not None and told["end"] == "finished"
    began = {name: small.record(name)["started_at"] for name in small.folders()}
    # Its run had ended at 9:10, and the pause of half an hour counts from there.
    assert datetime.fromisoformat(began[AGAIN]) == START + timedelta(minutes=40)
    assert small.agents() == [FIRST, AGAIN, SECOND]
    small.check(FIRST, AGAIN, SECOND, not_graded=(FIRST,))


@pytest.mark.parametrize("name", ["make", "_free"])
def test_killed_after_a_sleep_the_run_is_still_blamed_on_nobody(small: World, name: str) -> None:
    """The next runner has not seen the sleep. The run's folder says it."""

    def slept(scene: Scene) -> None:
        def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
            scene.time.close_lid(hours=3)
            relay_says(NO_CONNECTION, exit=1)(plan, use, staging)

        scene.leaves[FIRST] = left

    place = {"make": loop, "_free": loop.Runner}[name]
    assert small.start(slept, dies("after", place, name)) is None
    small.at = START + timedelta(hours=3, minutes=10)
    told = small.start()
    assert told is not None and told["end"] == "finished"
    assert small.record(FIRST)["harness_reason"].startswith("asleep: the computer slept for 3 h")
    # No outage, so there is no pause.
    assert small.record(AGAIN)["started_at"] == small.record(FIRST)["ended_at"]
    small.check(FIRST, AGAIN, SECOND, not_graded=(FIRST,))


# --- A job whose runs cost it nothing ---


def nth(number: int) -> str:
    return FIRST.replace(".a1", f".a{number}")


def for_nothing(runs: int) -> Prepare:
    """The service gives no answer to the first runs of the first job."""

    def prepare(scene: Scene) -> None:
        scene.leaves |= {nth(n): relay_says(NO_CONNECTION) for n in range(1, runs + 1)}

    return prepare


def test_killed_in_the_run_after_an_outage_the_job_is_not_given_up(small: World) -> None:
    """That run is the tenth, and the only one of them that is one of the ten that it can have."""

    def tenth(scene: Scene) -> None:
        scene.leaves[nth(10)] = lambda *_: die()

    assert small.start(for_nothing(9), tenth) is None
    small.at = START + timedelta(days=3)
    told = small.start()
    assert told is not None and told["end"] == "finished"
    # It has had three, so the other job came before its fourth.
    assert small.agents()[:5] == [nth(1), nth(2), nth(3), SECOND, nth(4)]
    assert small.agents()[-3:] == [nth(9), nth(10), nth(11)]
    lost = tuple(nth(n) for n in range(1, 10))
    small.check(*lost, SECOND, nth(11), not_graded=lost)


@pytest.mark.parametrize(
    ("crash", "second"),
    [
        (dies("after", loop, "make", nth=3), SECOND),
        (dies("after", db, "pause_lane", nth=3), SECOND),
        (dies("after", db, "finish", nth=3), SECOND),
        (dies("after", db, "claim_next", nth=4), SECOND.replace(".a1", ".a2")),
    ],
    ids=["kept", "paused", "closed", "the next one is claimed"],
)
def test_killed_after_its_third_run_a_job_waits_behind_the_others_all_the_same(
    small: World, crash: Prepare, second: str
) -> None:
    assert small.start(for_nothing(4), crash) is None
    small.at = START + timedelta(days=3)
    told = small.start(for_nothing(4))
    assert told is not None and told["end"] == "finished"
    assert told["made"] == [second, nth(4), nth(5)]
    lost = tuple(nth(n) for n in range(1, 5))
    small.check(*lost, second, nth(5), not_graded=lost)


# --- A campaign ---


@pytest.mark.parametrize("hours", [0, 20], ids=["the same day", "the next day"])
def test_killed_while_it_waits_for_the_next_day(small: World, hours: int) -> None:
    slept = dies("after", clock, "sleep", nth=3)
    assert small.start(leaves(first="allowance"), slept) is None
    small.at += timedelta(hours=hours)
    told = small.start()
    assert told is not None and told["end"] == "finished"
    # It waits only if there is still something to wait for.
    assert any("allowance is used up" in text for text in told["said"]) is (hours == 0)
    small.check(FIRST, AGAIN, SECOND, not_graded=(FIRST,))


@pytest.mark.parametrize(("what", "there"), [("docker", False), ("disk", 12.0)])
def test_killed_while_it_waits_for_docker_or_for_room(
    small: World, what: str, there: object
) -> None:
    """A quarter of an hour after it is missed."""
    assert small.start(
        lambda scene: setattr(scene, what, there), dies("after", clock, "sleep", nth=30)
    ) is None  # fmt: skip
    told = small.start()
    assert told is not None and told["end"] == "finished"
    small.check(FIRST, SECOND)


def test_killed_at_the_end_it_is_still_finished(small: World) -> None:
    assert small.start(dies("before", machine, "notify")) is None
    before = small.folders()
    told = small.start()
    assert told is not None and (told["end"], told["made"]) == ("finished", [])
    assert small.folders() == before
    small.check(FIRST, SECOND)


def test_killed_while_it_recovers_the_one_after_it_does(small: World) -> None:
    """Once with a dead run to remove, once with a kept one to grade."""
    assert small.start(in_the_middle) is None
    assert small.start(dies("before", db, "requeue_stale")) is None
    assert small.start(dies("after", db, "requeue_stale")) is None
    assert small.start(dies("after", loop, "make")) is None
    assert small.start(in_the_recovery) is None
    told = small.start()
    assert told is not None and told["end"] == "finished"
    assert small.agents() == [FIRST, AGAIN, SECOND]
    small.check(AGAIN, SECOND)


def in_the_recovery(scene: Scene) -> None:
    scene.grades[AGAIN] = lambda run: die()


def test_the_day_pages_do_not_depend_on_who_wrote_them(small: World) -> None:
    assert small.start(dies("after", db, "finish")) is None
    pages = small.path / "root" / "campaigns" / world.CAMPAIGN / "days"
    assert not pages.exists()
    small.start()
    page = (pages / "2026-12-24.md").read_text()
    assert FIRST in page and SECOND in page


def test_what_the_tests_leave_is_not_in_the_real_places() -> None:
    assert not (config.REPO_ROOT / "campaigns" / world.CAMPAIGN).exists()


# --- What is said of a standstill ---


def without_docker(scene: Scene) -> None:
    """For the first half of an hour of every runner."""
    scene.docker = False
    scene.time.later(lambda: setattr(scene, "docker", True), minutes=30)


@pytest.mark.parametrize(
    ("crash", "told_before"),
    [
        (dies("after", stills, "_write", nth=2), False),
        (dies("before", machine, "notify"), False),
        # The one state in which the owner may hear something twice.
        (dies("after", machine, "notify"), False),
        (dies("after", clock, "sleep", nth=30), True),
    ],
    ids=["it began", "not told", "told and not written down", "told"],
)
def test_killed_while_it_stands_still_the_owner_hears_of_it_all_the_same(
    small: World, crash: Prepare, told_before: bool
) -> None:
    assert small.start(without_docker, crash) is None
    small.at = START + timedelta(minutes=16)
    told = small.start(without_docker)
    assert told is not None and told["end"] == "finished"
    heard = [text for text in told["notices"] if "Docker does not answer" in text]
    # The new runner tells it after ten minutes of its own, also if the old one had told it.
    assert len(heard) == 1
    page = small.path / "root" / "campaigns" / world.CAMPAIGN / "days" / "2026-12-24.md"
    # The next runner missed it as well, so it was one and the same.
    assert "- 09:00 to 09:46: Docker does not answer." in page.read_text() or not told_before
    small.check(FIRST, SECOND)


def test_killed_after_it_was_over_the_owner_hears_of_it_again_if_it_comes_back(
    small: World,
) -> None:
    """Docker was started and the campaign went on, for a minute. So that is news, and not what the
    owner has heard."""
    assert small.start(without_docker, lambda scene: scene.time.later(die, minutes=32)) is None
    small.at = START + timedelta(minutes=33)
    told = small.start(without_docker)
    assert told is not None and told["end"] == "finished"
    assert sum("Docker does not answer" in text for text in told["notices"]) == 1
    small.check(AGAIN, SECOND)


def test_killed_while_nobody_was_told_the_next_runner_says_how_long_it_was(small: World) -> None:
    assert small.start(in_the_middle) is None
    small.at = START + timedelta(hours=8)
    told = small.start()
    assert told is not None and told["end"] == "finished"
    page = small.path / "root" / "campaigns" / world.CAMPAIGN / "days" / "2026-12-24.md"
    assert "- 09:00 to 17:00: no runner was at work" in page.read_text()


@pytest.mark.parametrize("when", ["before", "after"])
def test_killed_while_a_claim_is_taken_back(small: World, when: str) -> None:
    """The ledger could not be read, so no agent had begun."""

    def no_ledger(scene: Scene) -> None:
        def book(*args: Any) -> NoReturn:
            raise OSError("a locked file")

        allowance.book = book

    assert small.start(no_ledger, dies(when, db, "unclaim")) is None
    told = small.start()
    assert told is not None and told["end"] == "finished"
    made = FIRST if when == "after" else AGAIN
    assert told["made"] == [made, SECOND]
    small.check(made, SECOND)


def test_killed_while_something_fails_and_is_tried_again(small: World) -> None:
    def fails(scene: Scene) -> None:
        def enqueue(*args: Any) -> NoReturn:
            raise OSError("a locked file")

        db.enqueue = enqueue

    assert small.start(fails, dies("after", clock, "sleep", nth=2)) is None
    told = small.start()
    assert told is not None and told["end"] == "finished"
    small.check(FIRST, SECOND)


# --- In the middle of a file ---


def in_the_diff(scene: Scene) -> None:
    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        collect._scan_changed = lambda *args: die()
        base, final = (tar_of({"a.py": f"x = {number}\n"}) for number in (1, 2))
        collect.write_diff(base, final, staging / DIFF, secrets=[], ids=[])

    scene.leaves[FIRST] = left


def test_killed_while_the_change_is_written_both_workspaces_go_with_the_run(small: World) -> None:
    """The one before the agent and the one after it are unpacked then."""
    assert small.start(in_the_diff) is None
    assert list((small.path / "cache" / "staging").rglob("a.py")), "it was in the middle"
    told = small.start()
    assert told is not None and told["end"] == "finished"
    small.check(AGAIN, SECOND)


@pytest.mark.parametrize("nth", [1, 2], ids=["booked", "settled"])
def test_killed_while_the_allowance_is_written_the_last_one_stands(small: World, nth: int) -> None:
    ledger = small.path / "cache" / "allowance.json"

    def in_the_ledger(scene: Scene) -> None:
        real, writes = os.replace, count(1)

        def replace(source: Any, to: Any) -> None:
            if Path(to) == ledger and next(writes) == nth:
                die()
            real(source, to)

        os.replace = replace

    assert small.start(in_the_ledger) is None
    booked = json.loads(ledger.read_text()) if ledger.exists() else {}
    # What a run used is not known if its runner died: its whole budget counts.
    assert {name: found["end"] for name, found in booked.items()} == (
        {FIRST: None} if nth > 1 else {}
    )
    told = small.start()
    assert told is not None and told["end"] == "finished"
    small.check(AGAIN, SECOND)


# --- On a full disk ---


def fills(place: str) -> Prepare:
    """There is not a byte left from the first such write on, and after some time of waiting for
    room the runner is killed."""

    def prepare(scene: Scene) -> None:
        def filled(write: str) -> bool:
            if place not in write:
                return False
            scene.time.later(die, minutes=40)
            return True

        world.FullDisk(scene).fills = filled

    return prepare


def is_full(scene: Scene) -> None:
    """For the first hour of this runner."""
    world.FullDisk(scene)
    scene.disk = 0.0
    scene.time.later(lambda: setattr(scene, "disk", 90.0), hours=1)


@pytest.mark.parametrize(
    ("place", "made", "kept"),
    [
        ("transaction", [], FIRST),
        ("/.allowance.json", [], AGAIN),
        ("/new", [FIRST], AGAIN),
        ("/.run.json", [FIRST], AGAIN),
        ("/.grading.json", [FIRST], FIRST),
        ("/days", [FIRST], FIRST),
    ],
    ids=["not queued", "claimed", "to be read", "half saved", "to be graded", "done"],
)
def test_killed_while_it_waits_for_room_nothing_else_is_lost(
    small: World, place: str, made: list[str], kept: str
) -> None:
    """What had no room was in the memory of the runner alone, so at most the run in its hands is
    made again. The next runners have no room either: one is killed as well, and one gets some."""
    assert small.start(fills(place)) is None
    assert small.start(is_full, dies("after", clock, "sleep", nth=9)) is None
    told = small.start(is_full)
    assert told is not None and told["end"] == "finished"
    assert small.agents() == [*made, *([kept] if kept not in made else []), SECOND]
    small.check(kept, SECOND)
