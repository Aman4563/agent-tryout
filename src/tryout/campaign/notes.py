"""A page for each day of a campaign, in its folder: what ran, and how it stands. It is made anew
from the folders of the runs every time, so nothing is lost if it is."""

from __future__ import annotations

from datetime import UTC, date

from tryout import config, store
from tryout.campaign import words
from tryout.grade.failure import not_graded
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


def write(campaign: str, day: date, lanes: list[LaneStatus]) -> None:
    """The page of ``day``, by the clock of UTC, by which the allowance goes. A day without a run
    has none."""
    runs = [run for run in store.list_runs(campaign) if run.ended_at.astimezone(UTC).date() == day]
    if not runs:
        return
    lines = [
        f"# {day:%-d %B %Y}",
        "",
        "Written by the runner. All times are UTC.",
        "",
        "| Ended | Run | How it ended | Result |",
        "|---|---|---|---|",
    ]
    for run in sorted(runs, key=lambda run: run.ended_at):
        ended = f"{run.ended_at.astimezone(UTC):%H:%M}"
        lines.append(f"| {ended} | {run.run_id} | {words.ENDED[run.exit]} | {result(run)} |")
    done, total = sum(lane.done for lane in lanes), sum(lane.total for lane in lanes)
    lines += ["", f"{done} of {total} jobs have their result."]
    if dropped := sum(lane.dropped for lane in lanes):
        lines.append(f"{dropped} were given up; `drops.jsonl` says why.")
    for lane in lanes:
        if lane.state == "paused" and lane.until is not None and lane.done < lane.total:
            lines.append(f"`{lane.lane}` waits until {lane.until:%H:%M on %-d %B}: {lane.reason}.")
        if lane.state == "halted":
            lines.append(f"`{lane.lane}` waits for a person: {lane.reason}.")
    path = config.REPO_ROOT / "campaigns" / campaign / "days" / f"{day.isoformat()}.md"
    store.write_bytes_atomic(path, ("\n".join(lines) + "\n").encode())
