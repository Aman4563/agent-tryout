"""How a campaign stands, for a person who looks in on it. It only reads, so it can be asked while
a runner is at work."""

from __future__ import annotations

import math
from contextlib import closing
from datetime import timedelta
from statistics import median

from tryout import config, store
from tryout.campaign import clock, words
from tryout.campaign.lock import holder
from tryout.campaign.setup import Setup, load
from tryout.grade.failure import not_graded
from tryout.queue import db
from tryout.queue.db import LaneStatus
from tryout.queue.governor import load_limits
from tryout.sandbox import allowance
from tryout.schema import RunRecord


def status(campaign_id: str) -> str:
    setup = load(campaign_id)
    path = config.QUEUE_DIR / f"{campaign_id}.sqlite"
    if not path.is_file():
        start = f"uv run tryout run {campaign_id}"
        return f"Campaign {campaign_id} has not begun. Start it with `{start}`."
    with closing(db.init_db(path)) as conn:
        lanes, at_work = db.lane_status(conn), db.running(conn)
    who = holder()
    mine = who is not None and who.campaign == campaign_id
    done, total = sum(lane.done for lane in lanes), sum(lane.total for lane in lanes)
    lines = [f"Campaign {campaign_id}: {done} of {total} jobs have their result."]
    if who is not None and mine:
        lines.append(f"A runner has been at work since {words.when(who.since)}.")
        lines += [
            f"Now: {job.task_id}, pass {job.sample} of {setup.campaign.samples}, as {job.run_id}."
            for job in at_work
        ]
    elif open_ := [lane for lane in lanes if lane.done + lane.dropped < lane.total]:
        lines.append("No runner is at work.")
        if any(lane.state != "halted" for lane in open_):
            lines[-1] += f" Go on with `uv run tryout run {campaign_id}`."
        lines += [f"{job.run_id} was cut off, and is looked at first." for job in at_work]
    lines += ["", *_table(setup, lanes, mine), ""]
    floor = load_limits().disk_floor_gb
    for lane in lanes:
        if lane.state == "halted":
            why = words.stopped(lane.reason or "", campaign_id, floor)
            lines.append(f"{lane.lane} waits for you. {why}")
        elif _waits(lane) and lane.until is not None:
            lines.append(f"{lane.lane} goes on at {words.when(lane.until)}: {lane.reason}.")
    return "\n".join(lines).rstrip()


def _waits(lane: LaneStatus) -> bool:
    return lane.state == "paused" and lane.until is not None and lane.until > clock.now()


def _table(setup: Setup, lanes: list[LaneStatus], at_work: bool) -> list[str]:
    head = ("agent", "state", "done", "to be made again", "given up", "still to do")
    rows = [head]
    for lane in lanes:
        left = lane.total - lane.done - lane.dropped
        state = "at work" if at_work and lane.running else "ready"
        if not left:
            state = "finished"
        elif lane.state == "halted":
            state = "waits for you"
        elif _waits(lane):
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
    runs = [
        run
        for run in store.list_runs(setup.campaign.id)
        if setup.lanes.get(run.config_id) == lane.lane and not not_graded(run)
    ]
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
