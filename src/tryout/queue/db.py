"""The job queue, in SQLite: one job for each task, config and sample of a campaign.

A job is claimed and finished in one write transaction each, so a runner that dies leaves it
"running", and ``requeue_stale`` picks it up again. Jobs of one lane, which share a provider and
with it a quota, wait together.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from tryout import config, store
from tryout.grade.gates import shown
from tryout.queue.governor import Limits
from tryout.sandbox import docker
from tryout.schema import Campaign, RunRecord, Strict

State = Literal["queued", "running", "done", "retry", "dropped"]
LaneState = Literal["open", "paused", "halted"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    campaign TEXT NOT NULL,
    task_id TEXT NOT NULL,
    config_id TEXT NOT NULL,
    sample INTEGER NOT NULL,
    lane TEXT NOT NULL,
    "order" INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'queued',
    attempts INTEGER NOT NULL DEFAULT 0,
    runs INTEGER NOT NULL DEFAULT 0,
    run_id TEXT,
    error TEXT
);
CREATE TABLE IF NOT EXISTS lanes (
    lane TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    until TEXT,
    reason TEXT NOT NULL
);
"""


class Job(Strict):
    job_id: str
    campaign: str
    task_id: str
    config_id: str
    sample: int
    lane: str
    order: int
    state: State
    attempts: int  # those that count towards the limit
    runs: int  # all that were started; the number in ``run_id``
    run_id: str | None

    def ended(self) -> int:
        """How many of its runs are over."""
        return self.runs - (self.state == "running")


class LaneStatus(Strict):
    lane: str
    state: LaneState
    until: datetime | None
    reason: str | None  # why it is paused or halted
    done: int
    total: int
    running: int
    retry: int
    dropped: int


def init_db(path: Path) -> sqlite3.Connection:
    """Open the queue, one connection for each thread that uses it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(_SCHEMA)
    return conn


@contextlib.contextmanager
def _writing(conn: sqlite3.Connection) -> Iterator[None]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:  # on a full disk SQLite has gone back by itself
            conn.execute("ROLLBACK")
        raise


def _utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        raise ValueError("a time needs its time zone")
    return moment.astimezone(UTC)


def _job(conn: sqlite3.Connection, job_id: str) -> Job:
    row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    return Job.model_validate({key: row[key] for key in Job.model_fields})


def enqueue(conn: sqlite3.Connection, campaign: Campaign, lanes: dict[str, str]) -> int:
    """Add the campaign's jobs that are not there yet, and say how many. ``lanes`` names the
    lane of each config id."""
    jobs = [
        (task_id, cfg.id, sample, lanes[cfg.id], t * len(campaign.configs) + c)
        for sample in range(1, campaign.samples + 1)
        for t, task_id in enumerate(campaign.task_ids)
        for c, cfg in enumerate(campaign.configs)
    ]
    added = 0
    with _writing(conn):
        for task_id, config_id, sample, lane, order in jobs:
            key = f"{campaign.id}|{task_id}|{config_id}|{sample}"
            added += conn.execute(
                "INSERT OR IGNORE INTO jobs (job_id, campaign, task_id, config_id, sample, lane,"
                ' "order") VALUES (?, ?, ?, ?, ?, ?, ?)',
                (hashlib.sha256(key.encode()).hexdigest()[:16], campaign.id, task_id, config_id,
                 sample, lane, order),
            ).rowcount  # fmt: skip
    return added


def leave_out(conn: sqlite3.Connection, task_ids: set[str]) -> int:
    """Take the jobs of these tasks that have not run out of the queue, and say how many."""
    with _writing(conn):
        return sum(
            conn.execute(
                "DELETE FROM jobs WHERE task_id = ? AND state IN ('queued', 'retry')", (task_id,)
            ).rowcount
            for task_id in task_ids
        )


def discard(conn: sqlite3.Connection, job: Job) -> None:
    """Take a claimed job out of the queue: it gets no result, and waits for none."""
    with _writing(conn):
        conn.execute(
            "DELETE FROM jobs WHERE job_id = ? AND state = 'running' AND run_id = ?",
            (job.job_id, job.run_id),
        )


def claim_next(
    conn: sqlite3.Connection, lane: str, now: datetime, limits: Limits | None = None
) -> Job | None:
    """Take the lane's next job, every first sample before any second one. One that has had
    ``behind_after`` runs without a result comes after all others: it might never get one. Such
    jobs take turns. None if there is no job, or the lane is
    halted or still paused."""
    now, limits = _utc(now), limits or Limits()
    with _writing(conn):
        held = conn.execute("SELECT * FROM lanes WHERE lane = ?", (lane,)).fetchone()
        if held is not None:
            if held["state"] == "halted" or datetime.fromisoformat(held["until"]) > now:
                return None
            conn.execute("DELETE FROM lanes WHERE lane = ?", (lane,))
        row = conn.execute(
            "SELECT * FROM jobs WHERE lane = ? AND state IN ('queued', 'retry')"
            ' ORDER BY MAX(runs, ?), sample, "order" LIMIT 1',
            (lane, limits.behind_after - 1),
        ).fetchone()
        if row is None:
            return None
        # A run's name is never used twice, also after an attempt was given back.
        run_id = store.run_id(row["task_id"], row["config_id"], row["sample"], row["runs"] + 1)
        conn.execute(
            "UPDATE jobs SET state = 'running', attempts = attempts + 1, runs = runs + 1,"
            " run_id = ? WHERE job_id = ?",
            (run_id, row["job_id"]),
        )
        return _job(conn, row["job_id"])


def _record_drop(job: Job, attempts: int, reason: str, at: datetime) -> None:
    """One line for each dropped job, also if the commit after it fails and it comes again."""
    path = config.REPO_ROOT / "campaigns" / job.campaign / "drops.jsonl"
    old = path.read_text(encoding="utf-8") if path.is_file() else ""
    lines = (line for line in old.splitlines() if line.strip())
    if any(json.loads(line)["job_id"] == job.job_id for line in lines):
        return
    record = {"job_id": job.job_id, "task_id": job.task_id, "config_id": job.config_id,
              "reason": shown(reason), "attempts": attempts, "at": at.isoformat()}  # fmt: skip
    store.write_bytes_atomic(path, (old + json.dumps(record) + "\n").encode())


def _settle(
    conn: sqlite3.Connection,
    job: Job,
    outcome: Literal["done", "retry", "dropped"],
    error: str | None,
    count_attempt: bool,
    now: datetime,
    limits: Limits,
    free: int,
) -> Job:
    """Inside a write transaction."""
    current = _job(conn, job.job_id)
    if current.state != "running" or current.run_id != job.run_id:
        raise ValueError(f"{job.run_id} is not running")
    attempts = current.attempts - (0 if count_attempt else 1)
    state: State = outcome
    reason = error or "unknown"
    if outcome == "retry" and attempts >= limits.max_attempts:
        state = "dropped"
    elif outcome == "retry" and current.runs - free >= limits.max_runs:
        state = "dropped"
        reason = f"not finished after {current.runs} runs, the last: {reason}"
    if state == "dropped":
        _record_drop(current, attempts, reason, now)
    conn.execute(
        "UPDATE jobs SET state = ?, attempts = ?, error = ? WHERE job_id = ?",
        (state, attempts, error, job.job_id),
    )
    return _job(conn, job.job_id)


def finish(
    conn: sqlite3.Connection,
    job: Job,
    outcome: Literal["done", "retry", "dropped"],
    error: str | None,
    count_attempt: bool = True,
    *,
    now: datetime,
    limits: Limits | None = None,
    free: int = 0,
) -> Job:
    """Settle a claimed job, and return it as it is then. ``count_attempt=False`` gives the
    attempt back, as after a rate limit. A retry with no attempt left, or of a job that has had
    all its runs, is a drop, and every drop is written to the campaign's ``drops.jsonl``.
    ``free``: how many of its runs are none of those that it can have, as their folders say.
    ValueError if ``job`` is no longer the run that holds it."""
    limits = limits or Limits()
    with _writing(conn):
        return _settle(conn, job, outcome, error, count_attempt, _utc(now), limits, free)


def unclaim(conn: sqlite3.Connection, job: Job) -> None:
    """Take back a claim of which nothing came: no agent began, and nothing of its run is left. The
    next claim takes the same name."""
    with _writing(conn):
        conn.execute(
            "UPDATE jobs SET state = 'retry', attempts = attempts - 1, runs = runs - 1,"
            " run_id = NULL WHERE job_id = ? AND state = 'running' AND run_id = ?",
            (job.job_id, job.run_id),
        )


def running(conn: sqlite3.Connection) -> list[Job]:
    """The jobs that a run holds, or held when its runner died."""
    rows = conn.execute("SELECT job_id FROM jobs WHERE state = 'running' ORDER BY run_id")
    return [_job(conn, row["job_id"]) for row in rows.fetchall()]


def unfinished(conn: sqlite3.Connection) -> list[Job]:
    """The jobs that have no result yet and are not given up, one whole pass after the other."""
    rows = conn.execute(
        "SELECT job_id FROM jobs WHERE state NOT IN ('done', 'dropped') ORDER BY sample, \"order\""
    )
    return [_job(conn, row["job_id"]) for row in rows.fetchall()]


def missing(conn: sqlite3.Connection) -> list[str]:
    """The runs that gave a job its result, and whose folder is not in ``runs/``, where it is the
    only copy."""
    rows = conn.execute("SELECT campaign, run_id FROM jobs WHERE state = 'done' ORDER BY run_id")
    return [
        row["run_id"]
        for row in rows.fetchall()
        if not (store.run_dir(row["campaign"], row["run_id"]) / "run.json").is_file()
    ]


def adopt(conn: sqlite3.Connection, run: RunRecord) -> bool:
    """Tell the queue of a run that it does not know, as after its file was lost. The job counts
    as at work under that name, to be settled by what the run's folder says."""
    with _writing(conn):
        known = conn.execute(
            "UPDATE jobs SET state = 'running', attempts = 1, runs = ?, run_id = ?"
            " WHERE campaign = ? AND task_id = ? AND config_id = ? AND sample = ? AND runs < ?",
            (run.attempt, run.run_id, run.campaign, run.task_id, run.config_id, run.sample,
             run.attempt),
        )  # fmt: skip
        return known.rowcount == 1


def requeue_stale(
    conn: sqlite3.Connection,
    live_run_ids: set[str],
    *,
    now: datetime,
    remove: Callable[[str], list[str]] = docker.rm_by_label,
    limits: Limits | None = None,
    free: Callable[[Job], int] = lambda job: 0,
) -> list[Job]:
    """Take back the jobs of runs that are gone: remove what they left in Docker, then queue
    them again. The interruption is ours, so it uses no attempt; a job that has had all its runs
    is dropped. ``free`` tells of a job what it tells ``finish``. A run that left its grading is
    done. A job whose leftovers could not be removed stays "running", for the next call. Returns
    the jobs that were taken back."""
    now, limits = _utc(now), limits or Limits()
    taken = []
    for job in running(conn):
        if job.run_id is None or job.run_id in live_run_ids or remove(job.run_id):
            continue
        # A grading on disk is a result: to run the job again would make a second one.
        graded = (store.run_dir(job.campaign, job.run_id) / "grading.json").is_file()
        outcome: Literal["done", "retry"] = "done" if graded else "retry"
        error = None if graded else "interrupted"
        without = free(job)
        with _writing(conn):
            taken.append(_settle(conn, job, outcome, error, graded, now, limits, without))
    return taken


def pause_lane(conn: sqlite3.Connection, lane: str, until: datetime, reason: str) -> None:
    """Claim nothing on ``lane`` before ``until``. The latest call counts, so that a right end
    can replace a wrong one. A halt stays as it is."""
    with _writing(conn):
        conn.execute(
            "INSERT INTO lanes VALUES (?, 'paused', ?, ?) ON CONFLICT (lane) DO UPDATE SET"
            " until = excluded.until, reason = excluded.reason"
            " WHERE state = 'paused'",
            (lane, _utc(until).isoformat(timespec="microseconds"), reason),
        )


def halt_lane(conn: sqlite3.Connection, lane: str, reason: str) -> None:
    """Claim nothing on ``lane`` until somebody calls ``resume_lane``."""
    with _writing(conn):
        conn.execute("REPLACE INTO lanes VALUES (?, 'halted', NULL, ?)", (lane, reason))


def resume_lane(conn: sqlite3.Connection, lane: str) -> None:
    with _writing(conn):
        conn.execute("DELETE FROM lanes WHERE lane = ?", (lane,))


def lane_status(conn: sqlite3.Connection) -> list[LaneStatus]:
    """Every lane that has jobs or is halted, by name. A pause that has run out shows until the
    next claim."""
    held = {row["lane"]: row for row in conn.execute("SELECT * FROM lanes")}
    found = []
    # A halt is not to go unseen if the last job of its lane was taken out of the queue.
    for row in conn.execute(
        "SELECT lane, COUNT(job_id) AS total, TOTAL(state = 'done') AS done,"
        " TOTAL(state = 'running') AS running,"
        " TOTAL(state = 'retry') AS retry, TOTAL(state = 'dropped') AS dropped"
        " FROM (SELECT lane, job_id, state FROM jobs UNION ALL"
        " SELECT lane, NULL, NULL FROM lanes WHERE state = 'halted')"
        " GROUP BY lane ORDER BY lane"
    ):
        lane = held.get(row["lane"])
        until = lane["until"] if lane is not None else None
        found.append(
            LaneStatus(
                lane=row["lane"],
                state=lane["state"] if lane is not None else "open",
                until=datetime.fromisoformat(until) if until else None,
                reason=lane["reason"] if lane is not None else None,
                done=int(row["done"]),
                total=row["total"],
                running=int(row["running"]),
                retry=int(row["retry"]),
                dropped=int(row["dropped"]),
            )
        )
    return found
