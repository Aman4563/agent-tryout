"""How a campaign stands, for a person who looks in on it. It only reads, so it can be asked while
a runner is at work, and on a full disk."""

from __future__ import annotations

import math
import sqlite3
from contextlib import closing
from datetime import timedelta
from statistics import median

from tryout import config, freeze, store
from tryout.campaign import clock, ending, machine, notes, stills, words
from tryout.campaign.lock import holder
from tryout.campaign.setup import Setup, load
from tryout.campaign.stills import Kept, Still
from tryout.grade.failure import not_graded
from tryout.queue import db
from tryout.queue.db import Job, LaneStatus
from tryout.queue.governor import load_limits
from tryout.sandbox import allowance
from tryout.schema import RunRecord


def status(campaign_id: str) -> str:
    setup = load(campaign_id)
    path = config.QUEUE_DIR / f"{campaign_id}.sqlite"
    lanes: list[LaneStatus] = []
    unfinished: list[Job] = []
    missing: list[str] = []
    full, unread = machine.disk_is_full(), ""
    if path.is_file():
        try:
            with closing(db.init_db(path)) as conn:
                lanes, missing = db.lane_status(conn), db.missing(conn)
                unfinished = db.unfinished(conn)
        except sqlite3.OperationalError as error:  # on a full disk it opens only beside a runner
            unread = words.failure(error)
    who = holder()
    mine = who is not None and who.campaign == campaign_id
    kept = stills.look(campaign_id)
    # What it stands still for now, or what ended the last runner.
    still = next((still for still in kept.stills[-1:] if still.ended is None), None)
    waits = mine and still is not None and not still.over
    open_ = [lane for lane in lanes if lane.done + lane.dropped < lane.total]
    at_work = [job for job in unfinished if job.state == "running"]

    done, total = sum(lane.done for lane in lanes), sum(lane.total for lane in lanes)
    lines = [f"Campaign {campaign_id}: {done} of {total} jobs have their result."]
    if unread:
        lines = [f"Campaign {campaign_id}: how far it is can't be read now, as {unread}."]
    elif not lanes:
        lines = [f"Campaign {campaign_id} has not begun."]
    if missing:
        lines.append(words.missing(missing, campaign_id))
    if who is not None and mine:
        lines.append(f"A runner has been at work since {words.when(who.since)}.")
        lines += [
            f"Now: {job.task_id}, pass {job.sample} of {setup.campaign.samples}, as {job.run_id}."
            for job in at_work
        ]
    elif open_ or not lanes:
        lines.append(f"No runner is at work.{_last_runner(campaign_id, kept, still)}")
        # Only one runner can be at work, and none begins without the finished runs.
        if who is not None:
            lines[-1] += (
                f" Campaign {who.campaign} is, and there can be only one: start this one when "
                "that has ended."
            )
        elif not missing and (not lanes or any(lane.state != "halted" for lane in lanes)):
            how = "Go on" if lanes or unread else "Start it"
            if still is not None and still.over and still.todo.startswith(words.PUT_RIGHT):
                how = f"{words.PUT_RIGHT}, then {how[0].lower()}{how[1:]}"
            lines[-1] += f" {how} with `uv run tryout run {campaign_id}`."
        lines += [f"{job.run_id} was cut off, and is looked at first." for job in at_work]
    if lanes:
        lines += ["", *_table(setup, lanes, mine, waits), ""]
    floor = load_limits().disk_floor_gb
    if waits and still is not None:
        lines.append(words.stands_still(still.reason, still.todo, still.since))
        # Not if it is a quota that is used up.
        if still.reason in words.ROOM and (free := machine.disk_free_gb()) < floor:
            lines[-1] += f" {words.free_now(free)}"
    if full and not (waits and still is not None and still.reason == words.FULL):
        lines.append(words.is_full(floor, mine))
    for lane in open_:
        if lane.state == "halted":
            why = words.stopped(lane.reason or "", campaign_id)
            lines.append(f"{lane.lane} waits for you. {why}")
        elif not waits and _waits(lane) and lane.until is not None:
            lines.append(f"{lane.lane} goes on at {words.when(lane.until)}: {lane.reason}.")
        elif not waits and (silence := ending.silence(_runs_of(setup, lane.lane))):
            lines.append(words.silence(silence))
    after = _waiting(campaign_id, unfinished, mine)
    if out := sorted(freeze.dropped() & set(setup.campaign.task_ids)):
        after.append(words.left_out(out))
    for said in after:
        lines += [said] if lines[-1] == "" else ["", said]
    return "\n".join(lines).rstrip()


def _waiting(campaign_id: str, unfinished: list[Job], at_work: bool) -> list[str]:
    """The jobs that have had many runs, in a paragraph each, or in one line if they are many."""
    if notes.only_left(unfinished):
        told = notes.told_in(campaign_id, unfinished)
        return [words.only_left(unfinished, campaign_id, at_work, told=told)]
    most = load_limits().behind_after
    behind = [job for job in unfinished if job.ended() >= most]
    if len(behind) > 3:  # an outage hits many at once
        told = notes.told_in(campaign_id, behind)
        return [f"{words.many_wait(len(behind), most)} {told}".rstrip()]
    return [
        f"{words.waits_behind(job, job.ended())} {notes.told_in(campaign_id, [job])}".rstrip()
        for job in behind
    ]


def _last_runner(campaign_id: str, kept: Kept, still: Still | None) -> str:
    """How the last runner ended, if it was not at the end of the campaign."""
    if still is not None and still.over:
        return f" The last one stopped at {words.when(still.since)}: {still.reason}."
    sign = stills.last_sign(campaign_id)
    if not kept.running or sign is None:
        return ""
    return (
        " The last one was cut off, as by a crash or a power cut. Its last sign is from "
        f"{words.when(sign)}."
    )


def _runs_of(setup: Setup, lane: str) -> list[RunRecord]:
    runs = store.list_runs(setup.campaign.id)
    return [run for run in runs if setup.lanes.get(run.config_id) == lane]


def _waits(lane: LaneStatus) -> bool:
    return lane.state == "paused" and lane.until is not None and lane.until > clock.now()


def _table(setup: Setup, lanes: list[LaneStatus], at_work: bool, waits: bool) -> list[str]:
    head = ("agent", "state", "done", "to be made again", "given up", "still to do")
    rows = [head]
    for lane in lanes:
        left = lane.total - lane.done - lane.dropped
        state = "at work" if at_work and lane.running else "ready"
        if not left:
            state = "finished"
        elif lane.state == "halted":
            state = "waits for you"
        elif waits or _waits(lane):
            state = "waits"
        rows.append(
            (lane.lane, state, f"{lane.done}/{lane.total}", str(lane.retry), str(lane.dropped),
             _still(setup, lane, left))
        )  # fmt: skip
    widths = [max(len(row[at]) for row in rows) for at in range(len(head))]
    return [
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
        for row in rows
    ]


def _still(setup: Setup, lane: LaneStatus, left: int) -> str:
    """How long the rest takes, by the runs that there are: the work, and over how many days the
    allowance spreads it."""
    if not left:
        return "nothing"
    runs = [run for run in _runs_of(setup, lane.lane) if not not_graded(run)]
    said = "not known yet"
    if runs:
        minutes = median((run.ended_at - run.started_at).total_seconds() / 60 for run in runs)
        said = f"about {words.how_long(timedelta(minutes=minutes * left))} of work"
    if days := _days(setup, lane, runs, left):
        said += f", over {words.count(days, 'day')}"
    return said


def _days(setup: Setup, lane: LaneStatus, runs: list[RunRecord], left: int) -> int:
    """A run starts only if its whole budget fits in what is left of the day, and is then charged
    with what it used. 0 for an agent that costs nothing."""
    limits = [agent.cfg.limits for agent in setup.agents.values() if agent.lane == lane.lane]
    costs = [allowance.neurons(x.budget_input, x.budget_output) for x in limits if x]
    if not costs:
        return 0
    cost = max(costs)
    used = [
        allowance.neurons(run.usage.input_tokens, run.usage.output_tokens)
        for run in runs
        if run.usage.input_tokens is not None and run.usage.output_tokens is not None
    ]
    each = min(cost, median(used)) if used else cost
    a_day = 1 + int((allowance.NEURONS_A_DAY - cost) // max(each, 1.0))
    return math.ceil(left / a_day)
