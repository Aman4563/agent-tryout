"""The runner: one job after the other, for days if it has to.

Before every run it looks again at the computer, the allowance and what the campaign began with.
What it finds out is on the disk before it acts on it, so it can be killed anywhere: the next one
begins with what this one did not get to (``Runner.recover``)."""

from __future__ import annotations

import shutil
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Literal

from tryout import config, freeze, store
from tryout.agents.base import ExitClass, RawArtifacts
from tryout.campaign import clock, ending, machine, manifest, notes, words
from tryout.campaign.grading import Trouble, grade_kept
from tryout.campaign.journal import Journal
from tryout.campaign.lock import alone
from tryout.campaign.run import held_a_key, make
from tryout.campaign.setup import Keys, Setup, check_scanner, load
from tryout.campaign.setup import keys as read_keys
from tryout.grade.failure import not_graded
from tryout.queue import db
from tryout.queue.db import Job, LaneStatus
from tryout.queue.governor import (
    NO_ANSWER,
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
from tryout.schema import Manifest, RunRecord

End = Literal["finished", "time", "stopped"]

# The provider's clock may be behind ours, and its day not be over yet when ours is.
MARGIN = timedelta(minutes=5)
GRADING_TRIES = 3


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
    with _runner(setup, keys, until, amend, say) as runner:
        if enqueue_only:
            say(f"enqueued {runner.added}")
            return None
        say(f"Campaign {campaign_id}: {runner.have()}.")
        if resume:
            runner.resume()
        try:
            runner.recover()
            end = runner.work()
        except KeyboardInterrupt:
            runner.interrupted()
            raise
        runner.conclude(end)
        return end


def grade_campaign(campaign_id: str, *, say: Callable[[str], None] = print) -> list[str]:
    """Grade the runs that a stopped runner left ungraded, and start none. Returns the names of
    those that still have no grading."""
    setup = load(campaign_id)
    with _runner(setup, read_keys(setup), None, None, say) as runner:
        try:
            runner.recover()
        except KeyboardInterrupt:
            runner.interrupted()
            raise
        return [run.run_id for run in runner.ungraded()]


@contextmanager
def _runner(
    setup: Setup,
    keys: Keys,
    until: datetime | None,
    amend: str | None,
    say: Callable[[str], None],
) -> Iterator[Runner]:
    check_scanner()
    campaign = setup.campaign
    journal = Journal(campaign.id, say, setup.lanes, keys.known())
    with alone(campaign.id):
        try:
            _wait_for_docker(journal, lambda: False)
        except KeyboardInterrupt:
            say("Stopped. Nothing had begun.")
            raise
        before = manifest.read(campaign.id)
        images = manifest.images(setup)
        made_with = manifest.keep(setup, images, clock.now().astimezone(UTC).date(), amend)
        if before is not None and len(made_with.amendments) > len(before.amendments):
            changed = made_with.amendments[-1]["changed"]
            say(f"The change is written down, and all further runs are made with it: {changed}.")
        with closing(db.init_db(config.QUEUE_DIR / f"{campaign.id}.sqlite")) as conn:
            added = db.enqueue(conn, campaign, setup.lanes)
            runner = Runner(setup, made_with, keys, conn, journal, until, added)
            runner.added -= runner._leave_out_dropped()
            yield runner


def _wait_for_docker(journal: Journal, too_late: Callable[[], bool]) -> bool:
    return _wait_for(
        lambda: machine.docker_answers(),
        "Docker does not answer. Start Docker Desktop: the campaign goes on by itself as soon as "
        "it does.",
        journal,
        too_late,
    )


def _wait_for(
    there: Callable[[], bool], missing: str, journal: Journal, too_late: Callable[[], bool]
) -> bool:
    """False if it got too late meanwhile."""
    if there():
        return True
    journal.say(missing)
    journal.step("waits", missing)
    while not there():
        if too_late():
            return False
        clock.sleep(clock.STEP_S)
    journal.say("It does again.")
    journal.step("goes on")
    return True


@dataclass
class Runner:
    setup: Setup
    made_with: Manifest
    keys: Keys
    conn: sqlite3.Connection
    journal: Journal
    until: datetime | None
    added: int  # jobs that were not in the queue before
    limits: Limits = field(default_factory=load_limits)

    def __post_init__(self) -> None:
        self.id = self.setup.campaign.id
        self.say = self.journal.say
        self.governor = Governor(self.setup.lanes, self.limits, clock.now)

    def have(self) -> str:
        """How far the campaign is."""
        lanes = db.lane_status(self.conn)
        done, total = sum(lane.done for lane in lanes), sum(lane.total for lane in lanes)
        return f"{done} of {total} jobs have their result"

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
            self._leave_out_dropped()
            unfinished = [s for s in db.lane_status(self.conn) if s.done + s.dropped < s.total]
            lanes = [lane for lane in unfinished if lane.state != "halted"]
            if not lanes:
                return "stopped" if unfinished else "finished"
            now = clock.now()
            lane = min(lanes, key=lambda lane: _free_at(lane, now))
            start = _free_at(lane, now)
            if self._too_late(start):
                return "time"
            if start > now:
                self._wait(lane, start, now)
            elif not self._computer_is_ready(lane):
                return "time"
            elif machine.disk_free_gb() < self.limits.disk_floor_gb:
                self._halt_all(words.DISK)
            else:
                self._next(lane)

    def _leave_out_dropped(self) -> int:
        """A task that was dropped since the campaign began is not run any more."""
        if count := db.leave_out(self.conn, freeze.dropped() & set(self.setup.campaign.task_ids)):
            jobs = words.count(count, "job")
            self.say(f"{jobs} of dropped tasks are not run: tasks/drops.jsonl says why.")
        return count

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
        job = db.claim_next(self.conn, lane.lane, now)
        if job is None:
            db.halt_lane(self.conn, lane.lane, words.LEFTOVERS)
            return
        self.journal.step("claimed", of=job)
        done = sum(status.done + status.dropped for status in db.lane_status(self.conn))
        total = sum(status.total for status in db.lane_status(self.conn))
        self.say(
            f"Job {done + 1} of {total}: {job.task_id}, pass {job.sample} of "
            f"{self.setup.campaign.samples}, as {job.run_id}."
        )
        try:
            run = make(job, self.setup, self.keys, self.made_with, self.journal)
        except allowance.NoRoom as full:  # somebody else was faster
            db.pause_lane(self.conn, job.lane, full.reset_at + MARGIN, words.ALLOWANCE)
            self._finish(job, "retry", words.ALLOWANCE, count_attempt=False)
            return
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

    def _wait(self, lane: LaneStatus, start: datetime, now: datetime) -> None:
        reason = lane.reason or ""
        self.journal.step("waits", f"{lane.lane} until {start.isoformat()}: {reason}")
        self.say(
            f"{reason[:1].upper()}{reason[1:]}. The campaign goes on by itself at "
            f"{words.when(start)}, in {words.how_long(start - now)}. Leave this running, or stop "
            f"it with Ctrl-C and start it again later with `uv run tryout run {self.id}`."
        )
        clock.wait_until(start)

    def _computer_is_ready(self, lane: LaneStatus) -> bool:
        """Wait until it is. False if it got too late meanwhile."""
        if not _wait_for_docker(self.journal, self._too_late):
            return False
        if not self._cost(lane.lane):
            return True  # a scripted agent needs no network
        return _wait_for(
            lambda: machine.network_answers(),
            "The model's service cannot be reached. The campaign goes on by itself as soon as the "
            "network is back.",
            self.journal,
            self._too_late,
        )

    # --- From a kept run to a settled job ---

    def _settle(self, job: Job, run: RunRecord) -> None:
        graded = self._graded(run)
        if graded is None:
            return  # its result is still to come, and it keeps its job
        self._close(job, graded)
        day = clock.now().astimezone(UTC).date()
        for each in {day, graded.ended_at.astimezone(UTC).date()}:
            notes.write(self.id, each, db.lane_status(self.conn))

    def _graded(self, run: RunRecord) -> RunRecord | None:
        """The run's record once it has what it is to have. None if it can't be graded now: then
        its lane waits for a person, unless only the time was up."""
        if not_graded(run) or (store.run_dir(self.id, run.run_id) / "grading.json").is_file():
            return run
        known = self.keys.known()
        for _ in range(GRADING_TRIES):
            if not _wait_for_docker(self.journal, self._too_late):
                return None
            try:
                graded = grade_kept(
                    run, self.setup, self.made_with, known, self.journal,
                    lambda: self._halt_all(words.KEY_FOUND),
                )  # fmt: skip
            except Trouble as trouble:
                self.journal.step("grading failed", str(trouble), run)
                continue
            if not_graded(graded):
                self.say(f"Our own grader could not judge {run.run_id}, so it counts for nothing.")
            return graded
        db.halt_lane(self.conn, self.setup.lanes[run.config_id], words.UNGRADED)
        return None

    def _close(self, job: Job, run: RunRecord) -> None:
        """Settle the job by what is in the run's folder. What else follows from it, a pause or a
        stop, is stored first: after a crash in between, the job is still open and it all comes
        again."""
        silence = self._silence(job.lane)
        self._book_less(job, run)
        actions = self._decide(job, run, len(silence))
        for action in actions:
            match action:
                case PauseLane(until):
                    wait = self._why_no_more(run, until)
                    if wait == words.SILENCE and _is_news(silence):
                        machine.notify(words.silent(silence, until))
                    # Only the end of the provider's day is told by its clock.
                    margin = MARGIN if wait == words.ALLOWANCE else timedelta()
                    db.pause_lane(self.conn, job.lane, until + margin, wait)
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
        actions = self.governor.decide(run, seen, 0, machine.disk_free_gb(), faults, unanswered)
        return [*actions, HaltAll(words.KEY_FOUND)] if held_a_key(run) else actions

    def _why_no_more(self, run: RunRecord, until: datetime) -> str:
        if (run.harness_reason or "").startswith(f"{NO_ANSWER}: "):
            return words.SILENCE
        if run.given_back:
            return words.OUTAGE
        reset = allowance.next_reset(clock.now())
        return words.ALLOWANCE if until == reset else words.SERVICE

    # --- Runs without an answer of the model ---

    def _silence(self, lane: str) -> list[RunRecord]:
        """The lane's runs since the model last answered, the first of them first. Read from their
        folders, so it is the same after a restart. Where there is no telling, a run is left out."""
        row: list[RunRecord] = []
        for run in sorted(self._runs(), key=lambda run: run.ended_at, reverse=True):
            if self.setup.lanes[run.config_id] != lane:
                continue
            answered = ending.answered(store.run_dir(self.id, run.run_id))
            if answered:
                break
            if answered is False:
                row.append(run)
        return row[::-1]

    def _free(self, job: Job) -> int:
        """How many runs of a job are none of those that it can have: no agent was at work."""
        this = (job.task_id, job.config_id, job.sample)
        return sum(
            ending.answered(store.run_dir(self.id, run.run_id)) is False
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
        elif settled.state == "retry":
            self.say("That says nothing about the agent, so the run is made again.")

    # --- The end ---

    def conclude(self, end: End) -> None:
        lanes = db.lane_status(self.conn)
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
            halted = {lane.reason or "" for lane in lanes if lane.state == "halted"}
            floor = self.limits.disk_floor_gb
            why = " ".join(words.stopped(reason, self.id, floor) for reason in sorted(halted))
            text = f"The campaign waits for you. {why} {self.have()}."
        self.journal.step("ends", end)
        notes.write(self.id, clock.now().astimezone(UTC).date(), lanes)
        self.say(text)
        machine.notify(". ".join(text.split(". ")[:2]))  # there is little room for a notice

    def interrupted(self) -> None:
        """Ctrl-C, or the terminal was closed."""
        self.journal.step("interrupted")
        text = f"Stopped. Go on with `uv run tryout run {self.id}`: every finished run is kept."
        if db.running(self.conn):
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


def _is_news(silence: list[RunRecord]) -> bool:
    """Whether an outage is worth a notice again: after three runs without an answer in a row, as
    it may be over in an hour, and then with the first one of every day."""
    if len(silence) <= 3:
        return len(silence) == 3
    return _day(silence[-2].ended_at) != _day(silence[-1].ended_at)


def _day(moment: datetime) -> date:
    return moment.astimezone(UTC).date()


def _free_at(lane: LaneStatus, now: datetime) -> datetime:
    """When the lane may go on: now, or at the end of its pause."""
    return lane.until if lane.until is not None and lane.until > now else now
