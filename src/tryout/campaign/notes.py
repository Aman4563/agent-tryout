"""A page for each day of a campaign, in its folder: what ran, what stood still, and how it all
stands. It is made anew from the folders of the runs every time, so nothing is lost if it is."""

from __future__ import annotations

import contextlib
from contextlib import closing
from datetime import UTC, date, datetime

from tryout import config, store
from tryout.campaign import clock, stills, words
from tryout.campaign.stills import Still
from tryout.grade.failure import not_graded
from tryout.queue import db
from tryout.queue.db import LaneStatus
from tryout.schema import Grading, RunRecord


def result(run: RunRecord) -> str:
    """The result of a run, in words."""
    if not_graded(run):
        return "none: this says nothing about the agent"
    path = store.run_dir(run.campaign, run.run_id) / "grading.json"
    if not path.is_file():
        return "not graded yet"
    return words.RESULTS[Grading.model_validate_json(path.read_bytes()).failure_mode]


def _has_result(run: RunRecord) -> bool:
    folder = store.run_dir(run.campaign, run.run_id)
    return not not_graded(run) and (folder / "grading.json").is_file()


def write(campaign: str, day: date) -> None:
    """The page of ``day``, by the clock of UTC, by which the allowance goes. A day has none if
    nothing ran and nothing stood still for long. It stays as it is while finished runs are missing,
    or it would lose what it says of them. A page that can't be written now, as on a full disk, is
    no reason to stop: the next one is made anew."""
    with contextlib.suppress(Exception):
        lanes, missing = _queue(campaign)
        if not missing and (text := _page(campaign, day, lanes)):
            path = config.REPO_ROOT / "campaigns" / campaign / "days" / f"{day.isoformat()}.md"
            store.write_bytes_atomic(path, text.encode())


def _page(campaign: str, day: date, lanes: list[LaneStatus]) -> str | None:
    until_now = [run for run in store.list_runs(campaign) if stills.day_of(run.ended_at) <= day]
    runs = [run for run in until_now if stills.day_of(run.ended_at) == day]
    stood = [
        still
        for still in stills.look(campaign).stills
        if (still.is_long() or still.over) and day in still.days()
    ]
    if not runs and not stood:
        return None
    lines = [f"# {day:%-d %B %Y}", "", "Written by the runner. All times are UTC.", ""]
    if runs:
        lines += ["| Ended | Run | How it ended | Result |", "|---|---|---|---|"]
    for run in sorted(runs, key=lambda run: run.ended_at):
        ended = f"{run.ended_at.astimezone(UTC):%H:%M}"
        lines.append(f"| {ended} | {run.run_id} | {words.ended(run)} | {result(run)} |")
    if not runs:
        lines.append("No run ended on this day.")
    if stood:
        lines += ["", "The campaign stood still:", "", *(_line(still, day) for still in stood)]
    if lanes:
        done, total = sum(map(_has_result, until_now)), sum(lane.total for lane in lanes)
        lines += ["", f"{done} of {total} jobs have their result."]
    if day == stills.day_of(clock.now()):  # an older page is one of its day, also if made anew
        lines += _now(lanes, {still.reason for still in stood if still.ended is None})
    return "\n".join(lines) + "\n"


def _line(still: Still, day: date) -> str:
    since = _at(still.since, day)
    if still.ended is not None:
        return f"- {since} to {_at(still.ended, day)}: {still.reason}."
    until = f", until {_at(still.until, day)}" if still.until is not None else ""
    return f"- since {since}{until}: {still.reason}."


def _at(moment: datetime, day: date) -> str:
    moment = moment.astimezone(UTC)
    return f"{moment:%H:%M}" if moment.date() == day else f"{moment:%H:%M on %-d %B}"


def _queue(campaign: str) -> tuple[list[LaneStatus], list[str]]:
    """What it says of the lanes, and which finished runs are missing."""
    path = config.QUEUE_DIR / f"{campaign}.sqlite"
    if not path.is_file():
        return [], []
    with closing(db.init_db(path)) as conn:
        return db.lane_status(conn), db.missing(conn)


def _now(lanes: list[LaneStatus], said: set[str]) -> list[str]:
    """What else there is to say of today. ``said``: the reasons that the page has already."""
    lines = []
    if dropped := sum(lane.dropped for lane in lanes):
        lines.append(f"{dropped} were given up; `drops.jsonl` says why.")
    for lane in lanes:
        if lane.done + lane.dropped == lane.total:
            continue
        waits = lane.until is not None and lane.until > clock.now()
        if waits and lane.until is not None and lane.reason not in said:
            lines.append(f"`{lane.lane}` waits until {lane.until:%H:%M on %-d %B}: {lane.reason}.")
        if lane.state == "halted":
            lines.append(f"`{lane.lane}` waits for a person: {lane.reason}.")
    return lines
