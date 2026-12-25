"""Whatever makes a campaign stand still for more than ten minutes is said: a notice on the screen,
a reason in ``status`` and a line in the page of the day. And no runner ends without a word."""

from __future__ import annotations

import errno
import signal
import sqlite3
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.unit import campaign_world as world
from tests.unit.campaign_world import ALL, NO_CONNECTION, Scene, recorded, relay_says
from tests.unit.test_campaign_loop import used
from tryout import config, store
from tryout.campaign import loop, machine, manifest, notes, stills
from tryout.campaign.lock import alone
from tryout.campaign.patience import GaveUp
from tryout.campaign.setup import Refused
from tryout.campaign.status import status
from tryout.queue import db
from tryout.sandbox import allowance, docker, leftovers
from tryout.schema import RunRecord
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
    answered = record(FIRST.replace(".a1", ".a4")).started_at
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
def test_a_restart_keeps_since_when_and_tells_nothing_twice(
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
    assert sum("Docker does not answer" in text for text in scene.notices) == 1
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
    began = scene.time.now()
    over = began + 9 * MINUTE
    fails(monkeypatch, step, ERRORS[error], lambda: scene.time.now() < over)
    assert scene.run() == "finished"
    # No run was made for nothing, and none was lost, after all these tries.
    assert scene.names() == ALL and set(scene.jobs().values()) == {"done"}
    assert len(scene.notices) == 1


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
def test_a_full_disk_that_is_freed_again_stops_nothing(scene: Scene, minutes: int) -> None:
    scene.disk = 12.0
    scene.time.later(lambda: setattr(scene, "disk", 50.0), minutes=minutes)
    assert scene.run() == "finished" and len(scene.notices) == 1


def test_a_disk_that_stays_full_waits_for_a_person_after_ten_minutes(scene: Scene) -> None:
    began = scene.time.now()
    scene.disk = 12.0
    assert scene.run() == "stopped" and scene.plans == []
    assert timedelta(minutes=10) <= scene.heard[0] - began <= timedelta(minutes=11)
    assert len(scene.notices) == 1 and "20 GB" in scene.notices[0]
    assert "20 GB" in status(world.CAMPAIGN) and here(scene.heard[0]) in status(world.CAMPAIGN)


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


@pytest.mark.parametrize(
    "error",
    [
        # What SQLite said when the disk of a real computer was full.
        sqlite3.OperationalError("disk I/O error"),
        OSError(errno.ENOSPC, "No space left on device"),
        subprocess.CalledProcessError(1, ["docker", "ps"], stderr=b"cannot write\n"),
    ],
    ids=["queue", "file", "docker"],
)
def test_a_step_that_fails_for_want_of_room_says_so_and_not_what_it_looks_like(
    scene: Scene, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    scene.disk = 0.0
    with monkeypatch.context() as patch:
        fails(patch, "jobs", error, lambda: True)
        with pytest.raises(GaveUp, match="the disk is full"):
            scene.run()
    [notice] = scene.notices
    assert "the disk is full" in notice and "Make some room" in notice
    assert "Docker" not in notice and "I/O" not in notice
    assert "the disk is full" in status(world.CAMPAIGN)
    # The error's own words are in the log, for whoever looks into it.
    log = (config.LOGS / f"{world.CAMPAIGN}.jsonl").read_text()
    assert type(error).__name__ in log
    scene.disk = 90.0
    assert scene.run() == "finished"


def test_with_room_on_the_disk_an_error_of_the_queue_is_told_as_it_is(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    fails(monkeypatch, "jobs", sqlite3.OperationalError("disk I/O error"), lambda: True)
    with pytest.raises(GaveUp, match="disk I/O error"):
        scene.run()
    assert "the disk is full" not in scene.notices[0]


def test_a_disk_without_a_free_byte_ends_the_runner_with_a_word_to_its_owner(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not even the stop can be written down then. The runner tried for ever, and said no more."""

    def fails_if_full(module: Any, name: str, error: Exception) -> None:
        works = getattr(module, name)

        def call(*args: Any, **more: Any) -> Any:
            if scene.disk == 0:
                raise error
            return works(*args, **more)

        monkeypatch.setattr(module, name, call)

    fails_if_full(store, "write_bytes_atomic", OSError(errno.ENOSPC, "No space left on device"))
    for name in ("claim_next", "finish", "unclaim", "pause_lane", "halt_lane"):
        fails_if_full(db, name, sqlite3.OperationalError("disk I/O error"))
    scene.time.later(lambda: setattr(scene, "disk", 0.0), minutes=15)  # in the second run
    began = scene.time.now()
    with pytest.raises(GaveUp, match="the disk is full"):
        scene.run()
    assert scene.time.now() - began < timedelta(hours=1)
    assert "The campaign has stopped: the disk is full" in scene.notices[-1]
    assert "Make some room. Go on with `uv run tryout run small`" in scene.notices[-1]
    scene.disk = 90.0
    said = status(world.CAMPAIGN)
    assert "No runner is at work" in said and "or a full disk" in said
    assert "Go on with `uv run tryout run small`" in said
    assert scene.run() == "finished"
    # What the second run left could not be kept, and only that one is made again.
    assert scene.names() == [ALL[0], ALL[1], ALL[1].replace(".a1", ".a2"), *ALL[2:]]
