"""A page for each day of a campaign, in its folder: what ran, what stood still, and how it all
stands. It is made anew from the folders of the runs every time, so nothing is lost if it is."""

from __future__ import annotations

import contextlib
from collections import Counter
from contextlib import closing
from datetime import UTC, date, datetime

from tryout import config, freeze, store
from tryout.campaign import clock, ending, stills, words
from tryout.campaign.stills import Still
from tryout.grade.failure import not_graded
from tryout.queue import db
from tryout.queue.db import Job, LaneStatus
from tryout.queue.governor import load_limits
from tryout.schema import Grading, RunRecord

_ENDS = 10  # of a job's runs, in as many lines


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
        lanes, open_, missing = _queue(campaign)
        if not missing and (text := _page(campaign, day, lanes, open_)):
            path = config.REPO_ROOT / "campaigns" / campaign / "days" / f"{day.isoformat()}.md"
            store.write_bytes_atomic(path, text.encode())


def _page(campaign: str, day: date, lanes: list[LaneStatus], open_: list[Job]) -> str | None:
    until_now = [run for run in store.list_runs(campaign) if stills.day_of(run.ended_at) <= day]
    runs = [run for run in until_now if stills.day_of(run.ended_at) == day]
    kept = stills.look(campaign)
    stood = [
        still for still in kept.stills if (still.is_long() or still.over) and day in still.days()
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
        if only_left(open_):
            lines += ["", words.only_left(open_, campaign, kept.running)]
    today = day == stills.day_of(clock.now())
    out = freeze.dropped() & set(store.load_campaign(campaign).task_ids)
    if out and (today or any(run.task_id in out for run in runs)):
        lines += ["", words.left_out(sorted(out))]
    for tried in _behind(until_now):
        lines += ["", *_ends(tried)]
    return "\n".join(lines) + "\n"


def told_in(campaign: str, jobs: list[Job]) -> str:
    """Where the pages say what ended the runs of these jobs. Nothing, if none of them does: a job
    has no table before as many of its runs are kept."""
    pages: list[str] = []
    for path in sorted((config.REPO_ROOT / "campaigns" / campaign / "days").glob("*.md")):
        with contextlib.suppress(OSError):
            pages.append(path.read_text(encoding="utf-8"))
            if len(jobs) == 1 and f"\n{words.job(jobs[0])}, has had " in pages[-1]:
                last = f"campaigns/{campaign}/days/{path.name}"
    found = sum(any(f"\n{words.job(job)}, has had " in page for page in pages) for job in jobs)
    if not found:
        return ""
    if len(jobs) == 1:
        return f"{last} says what ended its runs."
    whose = "their runs" if found == len(jobs) else f"the runs of {found} of them"
    return f"The pages in campaigns/{campaign}/days/ say what ended {whose}."


def only_left(open_: list[Job]) -> bool:
    """Whether nothing is left but jobs that have had all the runs that a job can have. None of
    those counted, or they would be given up."""
    most = load_limits().max_runs
    return bool(open_) and all(job.ended() >= most for job in open_)


def _behind(runs: list[RunRecord]) -> list[list[RunRecord]]:
    """The runs of each job that waits behind the others by now, as the folders say."""
    limits, dropped = load_limits(), freeze.dropped()
    jobs: dict[tuple[int, str, str], list[RunRecord]] = {}
    for run in sorted(runs, key=lambda run: run.attempt):
        jobs.setdefault((run.sample, run.task_id, run.config_id), []).append(run)
    return [
        tried
        for (_, task, _), tried in sorted(jobs.items())
        if tried[-1].attempt >= limits.behind_after
        and task not in dropped
        and all(map(not_graded, tried))
        and tried[-1].attempt - sum(map(ending.is_free, tried)) < limits.max_runs
    ]


def _ends(tried: list[RunRecord]) -> list[str]:
    """What ended the runs of a job, the most frequent first, and how far they had come. An agent
    can bring that about itself, and only a person can tell."""
    number = tried[-1].attempt
    ends = Counter(map(ending.came_to, tried))
    ends[None, "cut off together with the runner"] = number - len(tried)
    lines = [
        words.waits_behind(tried[-1], number),
        "",
        "| Runs | Answers of the model | What came then |",
        "|---|---|---|",
    ]
    lines += [
        f"| {count} | {'not known' if answers is None else answers} | {what} |"
        for (answers, what), count in ends.most_common(_ENDS)
        if count
    ]
    if rest := sum(count for _, count in ends.most_common()[_ENDS:]):
        lines.append(f"| {rest} | | each something else |")
    # Only an error of the service after some answers can be of the agent's making.
    after_answers = sum(run.given_back is not None for run in tried)
    full = sum(map(ending.found_no_room, tried))
    other = words.LOST_TO_THE_DISK if 2 * full > number else words.NOT_ITS_DOING
    return [*lines, "", words.THE_SAME if 2 * after_answers > number else other]


def _line(still: Still, day: date) -> str:
    since = _at(still.since, day)
    if still.ended is not None:
        return f"- {since} to {_at(still.ended, day)}: {still.reason}."
    until = f", until {_at(still.until, day)}" if still.until is not None else ""
    return f"- since {since}{until}: {still.reason}."


def _at(moment: datetime, day: date) -> str:
    moment = moment.astimezone(UTC)
    return f"{moment:%H:%M}" if moment.date() == day else f"{moment:%H:%M on %-d %B}"


def _queue(campaign: str) -> tuple[list[LaneStatus], list[Job], list[str]]:
    """What it says of the lanes, the jobs that are still open, and which finished runs are
    missing."""
    path = config.QUEUE_DIR / f"{campaign}.sqlite"
    if not path.is_file():
        return [], [], []
    with closing(db.init_db(path)) as conn:
        return db.lane_status(conn), db.unfinished(conn), db.missing(conn)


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
