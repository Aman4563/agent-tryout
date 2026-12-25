"""The job queue: nothing is lost or run twice, and a lane stops when told to."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from tests.unit import factories
from tryout import config, store
from tryout.agents.base import ExitClass
from tryout.queue.db import (
    Job,
    adopt,
    claim_next,
    enqueue,
    finish,
    halt_lane,
    init_db,
    lane_status,
    pause_lane,
    requeue_stale,
    resume_lane,
    running,
    unclaim,
)
from tryout.queue.governor import Governor, Limits, PauseLane, Retry
from tryout.schema import Campaign

T = datetime(2026, 11, 3, 22, 0, tzinfo=UTC)
LANES = {"one": "a", "two": "b", "three": "b"}  # two configs share a lane


def campaign(tasks: int = 2, samples: int = 1, configs: tuple[str, ...] = ("one",)) -> Campaign:
    return factories.campaign().model_copy(
        update={
            "task_ids": [f"click-{3000 + n}" for n in range(tasks)],
            "samples": samples,
            "configs": [factories.agent_config(name, "fake") for name in configs],
        }
    )


@pytest.fixture
def conn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[sqlite3.Connection]:
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path)
    found = init_db(tmp_path / "queue" / "pilot.sqlite")
    yield found
    found.close()


def claim(conn: sqlite3.Connection, lane: str = "a", now: datetime = T) -> Job:
    job = claim_next(conn, lane, now)
    assert job is not None
    return job


def drops(root: Path) -> list[dict[str, object]]:
    path = root / "campaigns" / "pilot" / "drops.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_the_database_is_in_wal_mode(conn: sqlite3.Connection) -> None:
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_enqueue_idempotent(conn: sqlite3.Connection) -> None:
    plan = campaign(tasks=2, samples=2, configs=("one", "two", "three"))
    assert enqueue(conn, plan, LANES) == 12
    job = claim(conn)
    assert enqueue(conn, plan, LANES) == 0
    assert [(s.lane, s.total) for s in lane_status(conn)] == [("a", 4), ("b", 8)]
    assert job.run_id == "click-3000.one.s1.a1" and job.state == "running"
    assert len(job.job_id) == 16 and (job.attempts, job.lane) == (1, "a")


def test_a_config_without_a_lane_enqueues_nothing(conn: sqlite3.Connection) -> None:
    with pytest.raises(KeyError):
        enqueue(conn, campaign(configs=("one", "stray")), LANES)
    assert lane_status(conn) == []


def test_round_robin_by_sample(conn: sqlite3.Connection) -> None:
    enqueue(conn, campaign(tasks=2, samples=2, configs=("two", "three")), LANES)
    taken = []
    while job := claim_next(conn, "b", T):
        taken.append((job.sample, job.task_id, job.config_id))
        finish(conn, job, "done", None, now=T)
    assert taken == [
        (s, task, name)
        for s in (1, 2)
        for task in ("click-3000", "click-3001")
        for name in ("two", "three")
    ]


WORKER = """
import sys, time
from datetime import UTC, datetime
from pathlib import Path
from tryout.queue.db import claim_next, finish, init_db

database, markers, stuck = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
conn = init_db(database)
taken = 0
while job := claim_next(conn, "a", datetime.now(UTC)):
    taken += 1
    if stuck and taken == 2:
        Path(stuck).write_text(job.job_id)
        time.sleep(600)
    with open(markers / f"{job.job_id}.{job.runs}", "x"):
        pass
    finish(conn, job, "done", None, now=datetime.now(UTC))
"""


def test_kill9_resume_no_loss_no_dup(conn: sqlite3.Connection, tmp_path: Path) -> None:
    enqueue(conn, campaign(tasks=4), LANES)
    markers, stuck = tmp_path / "markers", tmp_path / "stuck"
    markers.mkdir()
    argv = [sys.executable, "-c", WORKER, str(tmp_path / "queue" / "pilot.sqlite"), str(markers)]
    worker = subprocess.Popen([*argv, str(stuck)])
    try:
        deadline = time.monotonic() + 60
        while not (stuck.exists() and stuck.read_text()):
            assert worker.poll() is None and time.monotonic() < deadline
            time.sleep(0.01)
    finally:
        worker.kill()  # SIGKILL
        worker.wait()
    removed: list[str] = []

    def remove(run_id: str) -> list[str]:
        removed.append(run_id)
        return []

    stale = requeue_stale(conn, set(), now=T, remove=remove)
    assert [(job.job_id, job.state) for job in stale] == [(stuck.read_text(), "retry")]
    assert removed == [stale[0].run_id]
    subprocess.run([*argv, ""], check=True, timeout=60)
    names = sorted(path.name for path in markers.iterdir())
    assert len(names) == 4 == len({name.split(".")[0] for name in names})
    assert f"{stale[0].job_id}.2" in names
    assert [(s.done, s.total) for s in lane_status(conn)] == [(4, 4)]


def test_a_live_run_is_left_alone(conn: sqlite3.Connection) -> None:
    enqueue(conn, campaign(), LANES)
    job = claim(conn)
    assert job.run_id is not None
    assert requeue_stale(conn, {job.run_id}, now=T, remove=lambda _: []) == []
    finish(conn, job, "done", None, now=T)


def test_a_job_with_something_left_behind_waits(conn: sqlite3.Connection) -> None:
    enqueue(conn, campaign(tasks=1), LANES)
    claim(conn)
    assert requeue_stale(conn, set(), now=T, remove=lambda _: ["container x"]) == []
    assert claim_next(conn, "a", T) is None
    assert len(requeue_stale(conn, set(), now=T, remove=lambda _: [])) == 1
    again = claim(conn)
    assert (again.attempts, again.runs) == (1, 2)


def test_429_pauses_lane_until_reset(conn: sqlite3.Connection) -> None:
    enqueue(conn, campaign(), LANES)
    job = claim(conn)
    governor = Governor(LANES, clock=lambda: T)
    record = factories.run_record().model_copy(update={"config_id": "one", "exit": "rate_limited"})
    reset = T + timedelta(minutes=10)
    actions = governor.decide(record, ExitClass("rate_limited", reset), 0)
    assert actions == [PauseLane(reset), Retry(count_attempt=False)]
    pause_lane(conn, "a", reset, "rate limited")
    finish(conn, job, "retry", "rate_limited", count_attempt=False, now=T)
    assert claim_next(conn, "a", T + timedelta(minutes=5)) is None
    [status] = lane_status(conn)
    assert (status.state, status.until, status.retry) == ("paused", reset, 1)
    again = claim(conn, now=T + timedelta(minutes=11))
    assert (again.job_id, again.attempts, again.runs) == (job.job_id, 1, 2)
    # The attempt is given back; the run's name is not, or it would overwrite the first one's files.
    assert again.run_id == "click-3000.one.s1.a2"
    assert lane_status(conn)[0].state == "open"


def test_the_latest_pause_counts_and_never_lifts_a_halt(conn: sqlite3.Connection) -> None:
    enqueue(conn, campaign(), LANES)
    pause_lane(conn, "a", T + timedelta(hours=20), "a reset time read wrong")
    pause_lane(conn, "a", T + timedelta(minutes=10), "rate limited")
    assert claim_next(conn, "a", T + timedelta(minutes=5)) is None
    assert claim_next(conn, "a", T + timedelta(minutes=11)) is not None
    halt_lane(conn, "a", "401")
    pause_lane(conn, "a", T, "rate limited")
    assert claim_next(conn, "a", T + timedelta(days=9)) is None
    assert lane_status(conn)[0].state == "halted"
    resume_lane(conn, "a")
    assert claim(conn).attempts == 1


def test_a_time_without_a_zone_is_refused(conn: sqlite3.Connection) -> None:
    with pytest.raises(ValueError, match="time zone"):
        pause_lane(conn, "a", datetime(2026, 11, 3), "x")
    with pytest.raises(ValueError, match="time zone"):
        claim_next(conn, "a", datetime(2026, 11, 3))


def test_drop_after_three_attempts_logged(conn: sqlite3.Connection, tmp_path: Path) -> None:
    enqueue(conn, campaign(tasks=1), LANES)
    for attempt in (1, 2, 3):
        job = claim(conn)
        assert job.attempts == attempt and drops(tmp_path) == []
        finish(conn, job, "retry", "model_mismatch", now=T)
    assert claim_next(conn, "a", T) is None
    assert drops(tmp_path) == [
        {"job_id": job.job_id, "task_id": "click-3000", "config_id": "one",
         "reason": "model_mismatch", "attempts": 3, "at": T.isoformat()}
    ]  # fmt: skip
    assert lane_status(conn)[0].dropped == 1


def test_an_interruption_uses_no_attempt_and_ten_runs_are_the_cap(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    enqueue(conn, campaign(tasks=1), LANES)
    for n in range(1, 11):
        assert drops(tmp_path) == []
        claim(conn)
        [job] = requeue_stale(conn, set(), now=T, remove=lambda _: [])
        assert (job.state, job.attempts, job.runs) == ("retry" if n < 10 else "dropped", 0, n)
    assert drops(tmp_path)[0]["reason"] == "not finished after 10 runs, the last: interrupted"


def test_the_limit_on_attempts_is_configuration(conn: sqlite3.Connection, tmp_path: Path) -> None:
    enqueue(conn, campaign(tasks=1), LANES)
    finish(conn, claim(conn), "retry", "oom", now=T, limits=Limits(max_attempts=1))
    assert len(drops(tmp_path)) == 1


def test_a_job_can_be_finished_once_and_by_its_own_run(conn: sqlite3.Connection) -> None:
    enqueue(conn, campaign(tasks=1), LANES)
    first = claim(conn)
    requeue_stale(conn, set(), now=T, remove=lambda _: [])
    second = claim(conn)
    with pytest.raises(ValueError, match="not running"):
        finish(conn, first, "done", None, now=T)
    finish(conn, second, "done", None, now=T)
    with pytest.raises(ValueError, match="not running"):
        finish(conn, second, "retry", None, now=T)


def test_a_job_that_never_counts_is_dropped_after_ten_runs_and_the_rest_go_on(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    enqueue(conn, campaign(tasks=3), LANES)
    taken = []
    while len(taken) < 30 and (job := claim_next(conn, "a", T)):
        taken.append(job.task_id)
        if job.task_id == "click-3000":
            finish(conn, job, "retry", "harness_error", count_attempt=False, now=T)
        else:
            finish(conn, job, "done", None, now=T)
    assert taken == ["click-3000"] * 3 + ["click-3001", "click-3002"] + ["click-3000"] * 7
    [drop] = drops(tmp_path)
    assert drop["reason"] == "not finished after 10 runs, the last: harness_error"
    assert drop["attempts"] == 0
    [status] = lane_status(conn)
    assert (status.done, status.dropped, status.running) == (2, 1, 0)


def test_a_job_that_had_three_runs_for_nothing_waits_behind_the_others(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    """None of its runs counts, so it is not given up. In front it would keep all others from their
    turn. Jobs like that take turns, as one of them may never get its result."""
    enqueue(conn, campaign(tasks=3, samples=2), LANES)
    never = {("click-3000", 1), ("click-3001", 1)}
    taken = []
    while len(taken) < 16:
        job = claim(conn)
        taken.append(str(job.run_id).replace("click-", "").replace(".one", ""))
        if (job.task_id, job.sample) in never:
            finish(conn, job, "retry", "x", count_attempt=False, now=T, free=job.runs)
        else:
            finish(conn, job, "done", None, now=T)
    assert taken[:6] == [f"{task}.s1.a{n}" for task in (3000, 3001) for n in range(1, 4)]
    # The others come in their usual order.
    assert taken[6:10] == ["3002.s1.a1", "3000.s2.a1", "3001.s2.a1", "3002.s2.a1"]
    assert taken[10:] == [f"{task}.s1.a{n}" for n in (4, 5, 6) for task in (3000, 3001)]
    assert drops(tmp_path) == []


def test_how_many_runs_put_a_job_behind_the_others_is_configuration(
    conn: sqlite3.Connection,
) -> None:
    enqueue(conn, campaign(tasks=2), LANES)
    limits, taken = Limits(behind_after=2), []
    for _ in range(3):
        job = claim_next(conn, "a", T, limits)
        assert job is not None
        taken.append(job.task_id)
        finish(conn, job, "retry", "x", count_attempt=False, now=T, limits=limits, free=job.runs)
    assert taken == ["click-3000", "click-3000", "click-3001"]


def test_a_run_that_was_graded_is_not_run_again(conn: sqlite3.Connection, tmp_path: Path) -> None:
    enqueue(conn, campaign(tasks=1), LANES)
    job = claim(conn)
    assert job.run_id is not None and lane_status(conn)[0].running == 1
    folder = store.run_dir(job.campaign, job.run_id)
    folder.mkdir(parents=True)
    (folder / "grading.json").write_text("{}")  # killed before ``finish``
    [taken] = requeue_stale(conn, set(), now=T, remove=lambda _: [])
    assert (taken.state, taken.attempts) == ("done", 1) and claim_next(conn, "a", T) is None
    assert drops(tmp_path) == []


def test_a_run_that_left_no_grading_is_run_again(conn: sqlite3.Connection) -> None:
    enqueue(conn, campaign(tasks=1), LANES)
    job = claim(conn)
    assert job.run_id is not None
    store.run_dir(job.campaign, job.run_id).mkdir(parents=True)  # killed on the way
    [taken] = requeue_stale(conn, set(), now=T, remove=lambda _: [])
    assert taken.state == "retry"


def test_a_run_that_the_queue_does_not_know_takes_its_job_back(conn: sqlite3.Connection) -> None:
    """The queue's file was lost, and the folders in ``runs/`` were not."""
    enqueue(conn, campaign(tasks=2), LANES)
    old = factories.run_record().model_copy(
        update={"campaign": "pilot", "task_id": "click-3000", "config_id": "one", "sample": 1}
    )
    second = old.model_copy(update={"run_id": "click-3000.one.s1.a2", "attempt": 2})
    first = old.model_copy(update={"run_id": "click-3000.one.s1.a1", "attempt": 1})
    assert adopt(conn, second) and not adopt(conn, first) and not adopt(conn, second)
    [job] = running(conn)
    assert (job.run_id, job.runs, job.attempts) == ("click-3000.one.s1.a2", 2, 1)
    # It is settled like any other, and the next run gets a name of its own.
    finish(conn, job, "retry", "harness_error", count_attempt=False, now=T)
    assert claim(conn).run_id == "click-3000.one.s1.a3"
    # What is not of this campaign is not taken.
    assert not adopt(conn, old.model_copy(update={"campaign": "other", "attempt": 9}))


def test_finish_tells_what_became_of_the_job(conn: sqlite3.Connection) -> None:
    enqueue(conn, campaign(tasks=2), LANES)
    limits = Limits(max_runs=1)
    dropped = finish(conn, claim(conn), "retry", "x", count_attempt=False, now=T, limits=limits)
    assert dropped.state == "dropped"
    assert finish(conn, claim(conn), "done", None, now=T).state == "done"


def test_a_claim_of_which_nothing_came_is_as_if_it_had_not_been(conn: sqlite3.Connection) -> None:
    enqueue(conn, campaign(tasks=1), LANES)
    first = claim(conn)
    for _ in range(20):
        unclaim(conn, first)
        again = claim(conn)
        assert (again.run_id, again.runs, again.attempts) == (first.run_id, 1, 1)
    # Only the run that holds the job can let it go.
    finish(conn, again, "retry", "x", now=T)
    second = claim(conn)
    unclaim(conn, first)
    assert running(conn) == [second]


def test_a_lane_that_stands_still_says_why(conn: sqlite3.Connection) -> None:
    enqueue(conn, campaign(), LANES)
    assert lane_status(conn)[0].reason is None
    halt_lane(conn, "a", "disk")
    assert lane_status(conn)[0].reason == "disk"


def test_a_drop_that_was_written_before_a_kill_is_not_written_twice(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    enqueue(conn, campaign(tasks=1), LANES)
    job = claim(conn)
    path = tmp_path / "campaigns" / "pilot" / "drops.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("\n" + json.dumps({"job_id": job.job_id}) + "\n")  # and a blank line
    finish(conn, job, "dropped", "no such task", now=T)
    assert path.read_text().count(job.job_id) == 1


def test_times_are_kept_in_utc(conn: sqlite3.Connection, tmp_path: Path) -> None:
    enqueue(conn, campaign(tasks=1), LANES)
    there = T.astimezone(timezone(timedelta(hours=5, minutes=30)))
    pause_lane(conn, "a", there, "rate limited")
    [status] = lane_status(conn)
    assert status.until is not None and status.until.utcoffset() == timedelta(0)
    finish(conn, claim(conn, now=there), "dropped", "x", now=there)
    assert drops(tmp_path)[0]["at"] == T.isoformat()


def test_a_claim_waits_for_another_writer(conn: sqlite3.Connection, tmp_path: Path) -> None:
    enqueue(conn, campaign(), LANES)
    database = tmp_path / "queue" / "pilot.sqlite"
    writing = threading.Event()
    results: list[object] = []

    def claim_beside() -> None:
        own = init_db(database)
        own.set_trace_callback(lambda sql: writing.set() if sql.startswith("UPDATE jobs") else None)
        try:
            results.append(claim_next(own, "a", T))
        except sqlite3.OperationalError as error:
            results.append(error)
        finally:
            own.close()

    other = init_db(database)
    other.execute("BEGIN IMMEDIATE")
    other.execute("UPDATE jobs SET error = 'x'")
    thread = threading.Thread(target=claim_beside)
    thread.start()
    # A claim that takes the write lock first gets no further until this commit.
    writing.wait(timeout=1)
    other.execute("COMMIT")
    other.close()
    thread.join(timeout=60)
    [job] = results
    assert isinstance(job, Job), job


def test_a_queue_that_has_no_room_says_so_and_is_as_before(conn: sqlite3.Connection) -> None:
    """SQLite goes back by itself then. To do that once more is an error of its own, and would be
    the one that is told."""
    enqueue(conn, campaign(), LANES)
    [pages] = conn.execute("PRAGMA page_count").fetchone()
    conn.execute(f"PRAGMA max_page_count = {pages}")
    with pytest.raises(sqlite3.OperationalError) as full:
        enqueue(conn, campaign(tasks=500), LANES)
    assert full.value.sqlite_errorcode == sqlite3.SQLITE_FULL
    assert [lane.total for lane in lane_status(conn)] == [2]
    conn.execute(f"PRAGMA max_page_count = {1000 * pages}")
    assert enqueue(conn, campaign(tasks=500), LANES) == 498
