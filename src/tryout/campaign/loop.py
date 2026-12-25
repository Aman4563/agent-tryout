"""The runner: one job after the other, for days if it has to.

Before every run it looks again at the computer, the allowance and what the campaign began with.
What it finds out is on the disk before it acts on it, so it can be killed anywhere: the next one
begins with what this one did not get to (``Runner.recover``)."""

from __future__ import annotations

import shutil
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal

from tryout import config, freeze, store
from tryout.agents.base import ExitClass, RawArtifacts
from tryout.campaign import clock, ending, machine, manifest, notes, words
from tryout.campaign.grading import Trouble, grade_kept
from tryout.campaign.journal import Journal
from tryout.campaign.lock import alone
from tryout.campaign.patience import PASSING, GaveUp, Patience
from tryout.campaign.run import held_a_key, make
from tryout.campaign.setup import Keys, Refused, Setup, check_scanner, load
from tryout.campaign.setup import keys as read_keys
from tryout.campaign.stills import Stills, day_of
from tryout.grade.failure import not_graded
from tryout.queue import db
from tryout.queue.db import Job, LaneStatus
from tryout.queue.governor import (
    NO_ANSWER,
    TASK_DROPPED,
    Action,
    Done,
    Governor,
    HaltAll,
    HaltLane,
    Limits,
    PauseLane,
    Retry,
    load_limits,
)
from tryout.sandbox import allowance, docker, leftovers
from tryout.sandbox.allowance import LedgerError
from tryout.schema import Campaign, Manifest, RunRecord

End = Literal["finished", "time", "stopped"]

# The provider's clock may be behind ours, and its day not be over yet when ours is.
MARGIN = timedelta(minutes=5)
GRADING_TRIES = 3
BETWEEN_TRIES_S = 60.0  # what is wrong may pass in this time


def run_campaign(
    campaign_id: str,
    until: datetime | None = None,
    enqueue_only: bool = False,
    *,
    resume: bool = False,
    amend: str | None = None,
    say: Callable[[str], None] = print,
) -> End | None:
    """Work on the campaign until it is finished, until no run could end by ``until`` any more, or
    until only a person can help. ``resume``: go on where it stopped for one. ``amend``: the reason
    for a change of what the campaign began with. Refused if it can't be run as it is."""
    setup = load(campaign_id)
    keys = Keys(None, {}) if enqueue_only else read_keys(setup)
    with _runner(setup, keys, until, amend, say, only_queue=enqueue_only) as runner:
        if enqueue_only:
            say(f"enqueued {runner.added}")
            return None
        return runner.go_on(resume)


def grade_campaign(campaign_id: str, *, say: Callable[[str], None] = print) -> list[str]:
    """Grade the runs that a stopped runner left ungraded, and start none. Returns the names of
    those that still have no grading."""
    setup = load(campaign_id)
    with _runner(setup, read_keys(setup), None, None, say) as runner:
        return runner.only_grade()


@contextmanager
def _runner(
    setup: Setup,
    keys: Keys,
    until: datetime | None,
    amend: str | None,
    say: Callable[[str], None],
    *,
    only_queue: bool = False,
) -> Iterator[Runner]:
    """The one runner on this computer. ``only_queue``: it runs nothing."""
    check_scanner()
    name = setup.campaign.id
    journal = Journal(name, say, setup.lanes, keys.known())
    stills = Stills(name, journal.clean, lambda day: notes.write(name, day))
    patience = Patience(name, journal, stills, load_limits().disk_floor_gb)
    with alone(name, patience.with_room):
        stills.read()
        with nullcontext() if only_queue else _at_work(name, stills):
            try:
                conn, made_with, added = patience.through(lambda: _open(setup, patience, amend))
            except KeyboardInterrupt:
                say("Stopped. Nothing had begun.")
                raise
            with closing(conn):
                yield Runner(setup, made_with, keys, conn, journal, stills, patience, until, added)


@contextmanager
def _at_work(campaign: str, stills: Stills) -> Iterator[None]:
    """However a runner ends, it leaves the reason for ``status`` and for the page of the day, and
    shows it on the screen, unless the owner has just stopped it. Until then the Mac is kept awake.
    Whoever is refused before this reads why where the command was given."""
    stills.start()
    with machine.kept_awake(), machine.disk_watched():
        try:
            yield
        except KeyboardInterrupt as stop:
            number = stop.args[0] if stop.args else None  # of the signal, if it was one
            again = words.start_again(campaign)
            stills.stop(words.signalled(number), again, notice=number is not None)
            raise
        except Exception as error:
            stills.stop(*_why(error, campaign))
            raise


def _why(error: Exception, campaign: str) -> tuple[str, str]:
    """Why a runner ended by an error, and what to do."""
    again = words.start_again(campaign)
    if isinstance(error, (Refused, LedgerError)):  # it says so itself
        return str(error).rstrip("."), f"{words.PUT_RIGHT}. {again}"
    if isinstance(error, GaveUp):
        return error.reason, error.todo
    log = config.LOGS / f"{campaign}.jsonl"
    more = f"{again} If it stops once more, the last line of {log} has the details."
    return f"a mistake of its own, {type(error).__name__}: {error}", more


def _open(
    setup: Setup, patience: Patience, amend: str | None
) -> tuple[sqlite3.Connection, Manifest, int]:
    """The queue with every job in it, what the runs are made with, and how many jobs are new."""
    campaign, say = setup.campaign, patience.journal.say
    check_results(campaign.id)
    patience.for_docker()
    before = manifest.read(campaign.id)
    images = manifest.images(setup)
    made_with = manifest.keep(setup, images, clock.now().astimezone(UTC).date(), amend)
    if before is not None and len(made_with.amendments) > len(before.amendments):
        changed = made_with.amendments[-1]["changed"]
        say(f"The change is written down, and all further runs are made with it: {changed}.")
    conn = db.init_db(config.QUEUE_DIR / f"{campaign.id}.sqlite")
    try:
        added = db.enqueue(conn, campaign, setup.lanes)
        return conn, made_with, added - _leave_out_dropped(conn, campaign, say)
    except BaseException:
        conn.close()
        raise


def check_results(campaign: str) -> None:
    """Refuse to go on without the runs that are finished: in the wrong folder, or if somebody took
    them away, the queue would still say that they are done."""
    path = config.QUEUE_DIR / f"{campaign}.sqlite"
    if not path.is_file():
        return
    with closing(db.init_db(path)) as conn:
        if gone := db.missing(conn):
            raise Refused(words.missing(gone, campaign))


def _leave_out_dropped(
    conn: sqlite3.Connection, campaign: Campaign, say: Callable[[str], None]
) -> int:
    """A task that was dropped since the campaign began is not run any more."""
    if count := db.leave_out(conn, freeze.dropped() & set(campaign.task_ids)):
        jobs = words.count(count, "job")
        say(f"{jobs} of dropped tasks are not run: tasks/drops.jsonl says why.")
    return count


@dataclass
class Runner:
    setup: Setup
    made_with: Manifest
    keys: Keys
    conn: sqlite3.Connection
    journal: Journal
    stills: Stills
    patience: Patience
    until: datetime | None
    added: int  # jobs that were not in the queue before
    limits: Limits = field(default_factory=load_limits)

    def __post_init__(self) -> None:
        self.id = self.setup.campaign.id
        self.say = self.journal.say
        self.governor = Governor(self.setup.lanes, self.limits, clock.now)
        self.longest = timedelta(hours=self.limits.max_pause_hours) + MARGIN

    def have(self) -> str:
        """How far the campaign is."""
        lanes = db.lane_status(self.conn)
        done, total = sum(lane.done for lane in lanes), sum(lane.total for lane in lanes)
        return f"{done} of {total} jobs have their result"

    def go_on(self, resume: bool) -> End:
        """From where the last runner got to until the end of the campaign, or of this runner."""

        def begin() -> None:
            self.say(f"Campaign {self.id}: {self.have()}.")
            if resume:
                self.resume()

        def work() -> End:
            if not self.patience.for_docker(self._too_late):
                return "time"
            self.recover()
            return self.work()

        try:
            self.patience.through(begin)
            end = self.patience.through(work)
            self.patience.through(lambda: self.conclude(end))
        except KeyboardInterrupt:
            self.interrupted()
            raise
        return end

    def only_grade(self) -> list[str]:
        try:
            self.patience.through(self.recover)
        except KeyboardInterrupt:
            self.interrupted()
            raise
        self.stills.finish()
        return [run.run_id for run in self.ungraded()]

    # --- What an earlier runner did not get to ---

    def resume(self) -> None:
        """A person has looked at what stopped it."""
        for lane in db.lane_status(self.conn):
            if lane.state == "halted":
                db.resume_lane(self.conn, lane.lane)
                self.journal.step("resumed", f"{lane.lane}: {lane.reason}")

    def recover(self) -> None:
        """Remove what dead runs left, grade the kept runs that have no grading, settle every job
        that a runner had in its hands, and let the others wait again."""
        leftovers.sweep()
        # No run is going on, so whatever has a run's name there was not finished.
        for left in sorted(config.STAGING.glob("*.s*.a*")):
            shutil.rmtree(left)
            self.say(f"Removed the unfinished output of {left.name}.")
        runs = self._runs()
        if unknown := sum(db.adopt(self.conn, run) for run in runs):
            self.say(
                f"Found results in runs/{self.id} that the queue did not know, as after its file "
                f"was deleted. It was put right from the folders of {words.count(unknown, 'run')}."
            )
        open_ = {job.run_id: job for job in db.running(self.conn)}
        for run in runs:
            if job := open_.get(run.run_id):
                self.say(f"{run.run_id} was not settled yet. That comes first.")
                self._settle(job, run)
            else:
                self._graded(run)
        self._take_back()

    def _runs(self) -> list[RunRecord]:
        """The kept runs of what the campaign has now."""
        tasks, agents = self.setup.tasks, self.setup.agents
        runs = store.list_runs(self.id)
        return [run for run in runs if run.task_id in tasks and run.config_id in agents]

    def ungraded(self) -> list[RunRecord]:
        return [
            run
            for run in self._runs()
            if not not_graded(run)
            and not (store.run_dir(self.id, run.run_id) / "grading.json").is_file()
        ]

    def _take_back(self) -> None:
        """Jobs whose run is gone wait again. One whose run is kept has a result to come."""
        kept = {
            job.run_id
            for job in db.running(self.conn)
            if job.run_id and (store.run_dir(self.id, job.run_id) / "run.json").is_file()
        }
        for job in db.requeue_stale(
            self.conn, kept, now=clock.now(), remove=docker.rm_by_label, limits=self.limits,
            free=self._free,
        ):  # fmt: skip
            self.journal.step("taken back", job.state, job)
            again = "It is made again" if job.state == "retry" else "It is given up"
            self.say(f"{job.run_id} was cut off in the middle. {again}.")

    # --- One job after the other ---

    def work(self) -> End:
        while True:
            _leave_out_dropped(self.conn, self.setup.campaign, self.say)
            unfinished = [s for s in db.lane_status(self.conn) if words.is_open(s)]
            lanes = [lane for lane in unfinished if lane.state != "halted"]
            if not lanes:
                return "stopped" if unfinished else "finished"
            now = clock.now()
            lane = min(lanes, key=lambda lane: _free_at(lane, now))
            start = _free_at(lane, now)
            if start > now + self.longest:
                start = now + self.longest
                db.pause_lane(self.conn, lane.lane, start, lane.reason or "")
                self.say(
                    "The clock was wrong when this pause was written down, or it is wrong now. No "
                    f"pause takes longer than {words.how_long(self.longest)}."
                )
            if self._too_late(start):
                return "time"
            if start > now:
                self._wait(lane, start)
            elif not self._computer_is_ready(lane):
                return "time"
            elif not _leave_out_dropped(self.conn, self.setup.campaign, self.say):
                self._next(lane)  # or it was dropped while the runner waited: look again
            self.patience.works()

    def _next(self, lane: LaneStatus) -> None:
        """Take the lane's next job, if there is room for it in the day."""
        now = clock.now()
        today = now.astimezone(UTC).date()
        self.made_with = manifest.keep(self.setup, self.made_with.images, today)
        leftovers.sweep()
        self._take_back()
        if self._cost(lane.lane) > allowance.left(now):
            reset = allowance.next_reset(now)
            db.pause_lane(self.conn, lane.lane, reset + MARGIN, words.ALLOWANCE)
            return
        job = db.claim_next(self.conn, lane.lane, now, self.limits)
        if job is None:
            held = {held.lane: held.state for held in db.lane_status(self.conn)}
            # A pause that was over goes on if the clock was put back a little. And on a full disk
            # Docker removes nothing, which passes.
            if held[lane.lane] == "open" and not machine.disk_is_full():
                db.halt_lane(self.conn, lane.lane, words.LEFTOVERS)
            return
        if not self.patience.with_room(lambda: _never_booked(str(job.run_id))):
            self.say(f"{job.run_id} had begun once before, and its folder is gone.")
            self._finish(job, "retry", "lost", count_attempt=False)
            return
        self.journal.step("claimed", of=job)
        done = sum(status.done + status.dropped for status in db.lane_status(self.conn))
        total = sum(status.total for status in db.lane_status(self.conn))
        self.say(
            f"Job {done + 1} of {total}: {job.task_id}, pass {job.sample} of "
            f"{self.setup.campaign.samples}, as {job.run_id}."
        )
        with clock.watched():
            began = clock.now()
            self._run(job)
            self.stills.slept(clock.slept(), began)

    def _run(self, job: Job) -> None:
        """From a job that is taken to one that is settled."""
        with_room, starts = self.patience.with_room, self.patience.agent_starts
        try:
            run = make(job, self.setup, self.keys, self.made_with, self.journal, with_room, starts)
        except allowance.NoRoom as full:  # somebody else was faster
            db.pause_lane(self.conn, job.lane, full.reset_at + MARGIN, words.ALLOWANCE)
            self._finish(job, "retry", words.ALLOWANCE, count_attempt=False)
            return
        except PASSING:
            # It is tried again and again, which is not to cost the job one run after the other.
            if with_room(lambda: _never_booked(str(job.run_id))):
                with_room(lambda: db.unclaim(self.conn, job))
            raise
        self.patience.works()
        if ending.found_no_room(run):
            self.patience.lost_a_run(run.started_at)
        else:
            self.stills.progress()
        took = words.how_long(run.ended_at - run.started_at)
        why = f": {words.plain(run.harness_reason)}" if run.harness_reason else ""
        self.say(f"After {took}, {words.ended(run)}{why}.")
        self._settle(job, run)

    def _cost(self, lane: str) -> float:
        """What a run of this lane may take of the day's allowance."""
        agents = [agent for agent in self.setup.agents.values() if agent.lane == lane]
        limits = [agent.cfg.limits for agent in agents if not agent.adapter.synthetic]
        costs = [allowance.neurons(x.budget_input, x.budget_output) for x in limits if x]
        return max(costs, default=0.0)

    def _too_late(self, start: datetime | None = None) -> bool:
        """Whether a run that starts then may not end in the time that the owner gave."""
        if self.until is None:
            return False
        longest = timedelta(minutes=self.setup.campaign.p90_job_minutes)
        return (start or clock.now()) + longest > self.until

    def _wait(self, lane: LaneStatus, start: datetime) -> None:
        reason = lane.reason or ""
        silence = self._silence(lane.lane) if reason in (words.SILENCE, words.SERVICE) else []
        # An outage began with its first run, and has notices of its own.
        since = silence[0].started_at if silence else None
        self.patience.until(start, reason, self.longest, since=since, quiet=bool(silence))

    def _computer_is_ready(self, lane: LaneStatus) -> bool:
        """Wait until it is. False if it got too late meanwhile."""
        if not self.patience.for_docker(self._too_late):
            return False
        # A scripted agent needs no network.
        if self._cost(lane.lane) and not self.patience.for_network(self._too_late):
            return False
        return self.patience.for_room(self._too_late)

    # --- From a kept run to a settled job ---

    def _settle(self, job: Job, run: RunRecord) -> None:
        graded = self._graded(run)
        if graded is None:
            return  # its result is still to come, and it keeps its job
        self._close(job, graded)
        for day in {day_of(clock.now()), day_of(graded.ended_at)}:
            notes.write(self.id, day)

    def _graded(self, run: RunRecord) -> RunRecord | None:
        """The run's record once it has what it is to have. None if it can't be graded now: then
        its lane waits for a person, unless only the time was up."""
        if not_graded(run) or (store.run_dir(self.id, run.run_id) / "grading.json").is_file():
            return run
        known = self.keys.known()
        for tried in range(GRADING_TRIES):
            if tried:
                clock.sleep(BETWEEN_TRIES_S)
            if run.task_id in freeze.dropped():  # also if it was dropped since the last try
                return self._set_aside(run)
            if not self.patience.for_docker(self._too_late):
                return None
            try:
                graded = grade_kept(
                    run, self.setup, self.made_with, known, self.journal,
                    lambda: self._halt_all(words.KEY_FOUND),
                )  # fmt: skip
            except Trouble as trouble:
                self.journal.step("grading failed", str(trouble), run)
                continue
            self.patience.works()
            self.stills.progress()
            if not_graded(graded):
                self.say(f"Our own grader could not judge {run.run_id}, so it counts for nothing.")
            return graded
        if run.task_id in freeze.dropped():
            return self._set_aside(run)
        db.halt_lane(self.conn, self.setup.lanes[run.config_id], words.UNGRADED)
        return None

    def _set_aside(self, run: RunRecord) -> RunRecord:
        """A run of a dropped task that has no grade yet gets none. It is kept, and says why."""
        reason = f"{TASK_DROPPED}: its task was dropped, after the run ended {run.exit}"
        changed = run.model_copy(update={"exit": "harness_error", "harness_reason": reason})
        store.write_json_atomic(store.run_dir(self.id, run.run_id) / "run.json", changed)
        self.journal.step("set aside", reason, changed)
        self.say(f"{run.run_id} is not graded: its task was dropped.")
        return changed

    def _take_out(self, job: Job, run: RunRecord) -> None:
        """The job of a dropped task is over with this run, whatever it ended with. Nothing that
        it ended with holds the lane: what is wrong beyond this task, the next run meets too."""
        self._book_less(job, run)
        if held_a_key(run):
            self._halt_all(words.KEY_FOUND)
        if not_graded(run):
            db.discard(self.conn, job)
            self.journal.step("closed", "its task was dropped", job)
        else:  # it has its grade
            self._finish(job, "done", None)

    def _close(self, job: Job, run: RunRecord) -> None:
        """Settle the job by what is in the run's folder. What else follows from it, a pause or a
        stop, is stored first: after a crash in between, the job is still open and it all comes
        again."""
        if job.task_id in freeze.dropped():
            return self._take_out(job, run)
        silence = self._silence(job.lane)
        self._book_less(job, run)
        actions = self._decide(job, run, len(silence))
        for action in actions:
            match action:
                case PauseLane(until):
                    wait = self._why_no_more(run, until)
                    # Only the end of the provider's day is told by its clock.
                    margin = MARGIN if wait == words.ALLOWANCE else timedelta()
                    db.pause_lane(self.conn, job.lane, until + margin, wait)
                    # Not before it: this is done again for as long as the queue can't be written.
                    if wait in (words.SILENCE, words.SERVICE) and _is_news(silence):
                        machine.notify(words.silent(silence, until))
                case HaltLane(reason):
                    db.halt_lane(self.conn, job.lane, reason)
                case HaltAll(reason):
                    self._halt_all(reason)
                case Done() | Retry():
                    pass
        for action in actions:
            match action:
                case Done(why):
                    self._finish(job, "done", why)
                    self.say(f"Result: {notes.result(run)}.")
                case Retry(count_attempt):
                    ours = run.harness_reason or run.given_back or words.ENDED[run.exit]
                    self._finish(job, "retry", ours, count_attempt)
                case _:
                    pass

    def _decide(self, job: Job, run: RunRecord, unanswered: int) -> list[Action]:
        folder = store.run_dir(self.id, run.run_id)
        seen = ExitClass("error", None)
        if run.exit == "rate_limited":  # when does it go on?
            raw = RawArtifacts.of(folder)
            seen = self.setup.agents[run.config_id].adapter.classify_exit(raw, run.exit_code)
        elif run.exit == "auth_failed" and (log := ending.relay_log(folder)) and log.ended:
            seen = ExitClass("auth_failed", None, str(log.ended.upstream_status))
        faults = sum(
            ending.is_relay_fault(other.harness_reason)
            for other in store.list_runs(self.id)
            if (other.task_id, other.config_id, other.sample)
            == (job.task_id, job.config_id, job.sample)
        )
        actions = self.governor.decide(run, seen, 0, faults, unanswered)
        return [*actions, HaltAll(words.KEY_FOUND)] if held_a_key(run) else actions

    def _why_no_more(self, run: RunRecord, until: datetime) -> str:
        if (run.harness_reason or "").startswith(f"{NO_ANSWER}: "):
            return words.SILENCE
        if run.given_back:
            return words.OUTAGE
        if run.exit == "harness_error":
            return words.OURS
        reset = allowance.next_reset(clock.now())
        return words.ALLOWANCE if until == reset else words.SERVICE

    # --- Runs without an answer of the model ---

    def _silence(self, lane: str) -> list[RunRecord]:
        return ending.silence(
            [run for run in self._runs() if self.setup.lanes[run.config_id] == lane]
        )

    def _free(self, job: Job) -> int:
        """How many runs of a job are none of those that it can have."""
        this = (job.task_id, job.config_id, job.sample)
        return sum(
            ending.is_free(run)
            for run in self._runs()
            if (run.task_id, run.config_id, run.sample) == this
        )

    def _book_less(self, job: Job, run: RunRecord) -> None:
        """Where the service gives no count, a run is booked with the most that it can have used.
        In an outage that would use up the day for nothing."""
        log = ending.relay_log(store.run_dir(self.id, run.run_id))
        if log is None or ending.answered(store.run_dir(self.id, run.run_id)):
            return
        left = _correct(run.run_id, ending.may_have_used(log), self._cost(job.lane))
        if left >= 1:
            self.say(
                f"The service may have counted some of it, so {left:.0f} units of the day's "
                f"{allowance.NEURONS_A_DAY} stay booked for it."
            )

    def _halt_all(self, reason: str) -> None:
        for lane in set(self.setup.lanes.values()):
            db.halt_lane(self.conn, lane, reason)
        self.journal.step("stopped", reason)

    def _finish(
        self,
        job: Job,
        outcome: Literal["done", "retry"],
        why: str | None,
        count_attempt: bool = True,
    ) -> None:
        settled = db.finish(
            self.conn, job, outcome, why, count_attempt, now=clock.now(), limits=self.limits,
            free=self._free(job),
        )  # fmt: skip
        self.journal.step("closed", f"{settled.state}: {why or ''}", job)
        if settled.state == "dropped":
            self.say(
                f"{job.task_id}, pass {job.sample}, is given up after {settled.runs} runs without "
                f"a result. The last one: {words.plain(why or '')}. The report names it."
            )
        elif settled.state == "retry" and settled.runs == self.limits.behind_after:
            self.say(
                f"{words.waits_behind(settled, settled.runs)} The page of the day says what ended "
                "its runs."
            )
        elif settled.state == "retry":
            self.say("That says nothing about the agent, so the run is made again.")

    # --- The end ---

    def conclude(self, end: End) -> None:
        lanes, reason = db.lane_status(self.conn), words.NO_TIME
        if end == "finished":
            text = f"Finished: {self.have()}. "
            if dropped := sum(lane.dropped for lane in lanes):
                text += f"{words.count(dropped, 'job')} did not get one: "
                text += f"campaigns/{self.id}/drops.jsonl says why. "
            text += f"Build the report with `uv run tryout report --campaign {self.id}`."
        elif end == "time":
            text = (
                f"Stopped, as another run might not end in the time that you gave. {self.have()}. "
                f"Go on with `uv run tryout run {self.id}`."
            )
        else:
            halted = sorted({lane.reason or "" for lane in lanes if lane.state == "halted"})
            reason = ", and ".join(halted)
            why = " ".join(words.stopped(each, self.id) for each in halted)
            text = f"The campaign waits for you. {why} {self.have()}."
        self.journal.step("ends", end)
        if end == "finished":
            self.stills.finish()
        else:
            self.stills.stop(reason, notice=False)
        notes.write(self.id, day_of(clock.now()))
        self.say(text)
        short = ". ".join(text.split(". ")[:2])  # there is little room in a notice
        if end == "stopped":
            short += f". `uv run tryout status {self.id}` says what to do."
        machine.notify(short)

    def interrupted(self) -> None:
        """Ctrl-C, or the terminal was closed."""
        self.journal.step("interrupted")
        text = f"Stopped. Go on with `uv run tryout run {self.id}`: every finished run is kept."
        # One whose run is kept is graded at the next start, and not made again.
        if any(
            not (store.run_dir(self.id, str(job.run_id)) / "run.json").is_file()
            for job in db.running(self.conn)
        ):
            text += (
                " The one that was cut off is made again. How much of the allowance it used is not "
                "known, so its whole budget counts for today and tomorrow."
            )
        self.say(text)


def _correct(run_id: str, tokens: tuple[int, int], a_run: float) -> float:
    """Lower what a settled run is booked with to these tokens, and never leave so much that a
    whole run, which costs ``a_run``, no longer fits into the day. To book too little costs one more
    attempt and never money: the plan is a free one, and the service refuses what is over it.
    Returns what stays booked. ``allowance.settle`` takes a run only once, so this is done under the
    same lock."""
    with allowance._bookings() as found:
        booking = found.get(run_id)
        if booking is None:  # its day is long over
            return 0.0
        others = [other for name, other in found.items() if name != run_id]
        last = booking.end or booking.start + timedelta(days=1)  # its runner died before the end
        fullest = max(
            sum(other.cost for other in others if other.counts_on(day))
            for day in {booking.start, last}
        )
        room = max(0.0, allowance.NEURONS_A_DAY - fullest - a_run)
        cost = min(booking.cost, allowance.neurons(*tokens), room)
        found[run_id] = booking.model_copy(update={"cost": cost})
    return cost


def _never_booked(run_id: str) -> bool:
    """Whether a run has used nothing, as its agent never began. Then its booking is gone, and it
    can be made under the same name. A name that has used something is not free, also if the queue
    knows nothing of it, as after its file was lost."""
    with allowance._bookings() as found:
        booking = found.get(run_id)
        if booking is not None and (booking.end is None or booking.cost > 0):
            return False
        found.pop(run_id, None)
    return True


def _is_news(silence: list[RunRecord]) -> bool:
    """Whether an outage is worth a notice again: after three runs without an answer in a row, as
    it may be over in an hour, and then with the first one of every day."""
    if len(silence) <= 3:
        return len(silence) == 3
    return day_of(silence[-2].ended_at) != day_of(silence[-1].ended_at)


def _free_at(lane: LaneStatus, now: datetime) -> datetime:
    """When the lane may go on: now, or at the end of its pause."""
    return lane.until if lane.until is not None and lane.until > now else now
