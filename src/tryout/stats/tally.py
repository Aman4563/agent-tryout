"""From graded runs to the counts and scores that the statistics are made of.

A run has one of three results. Only "solved" counts as solved, and "unread" (it passes the tests
and a person has yet to read it) is counted on its own. A run that the harness, a rate limit or a
failed sign-in ended, or that was given back as the model's provider failed, says nothing about the
agent: it is counted apart and scores nothing.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from statistics import median

from tryout.grade.failure import NOT_GRADED, not_graded
from tryout.schema import Grading, RunRecord, Strict
from tryout.stats.passk import TaskScore


@dataclass(frozen=True)
class GradedRun:
    run: RunRecord
    grading: Grading | None  # None for a run that was never graded


class Tally(Strict):
    runs: int  # the agent's own; the next three add up to it
    solved: int
    not_solved: int
    unread: int
    unstable: int  # of ``runs``, those whose test runs disagreed
    not_counted: int  # runs that say nothing about the agent


def _usable(runs: Sequence[GradedRun]) -> list[tuple[RunRecord, Grading]]:
    """The runs that are the agent's doing, each with its grading.

    Raises ValueError rather than leave a result out, or count a task twice: for a run that
    should have a grading and has none, and for two usable attempts at the same sample.
    """
    found: list[tuple[RunRecord, Grading]] = []
    seen: set[tuple[str, str, str, int]] = set()
    for item in runs:
        run, grading = item.run, item.grading
        if grading is not None and grading.run_id != run.run_id:
            raise ValueError(f"the grading of {run.run_id} belongs to {grading.run_id}")
        if not_graded(run):
            continue
        if grading is None:
            raise ValueError(f"{run.run_id} has no grading")
        if grading.failure_mode in NOT_GRADED.values():
            continue
        key = (run.campaign, run.task_id, run.config_id, run.sample)
        if key in seen:
            raise ValueError(f"{run.run_id}: more than one usable attempt at this sample")
        seen.add(key)
        found.append((run, grading))
    return found


def tally(runs: Sequence[GradedRun]) -> Tally:
    usable = _usable(runs)
    verdicts = [grading.verdict for _, grading in usable]
    return Tally(
        runs=len(usable),
        solved=verdicts.count("solved"),
        not_solved=verdicts.count("not_solved"),
        unread=verdicts.count("unread"),
        unstable=sum(grading.unstable for _, grading in usable),
        not_counted=len(runs) - len(usable),
    )


def task_score(task_id: str, repo: str, runs: Sequence[GradedRun]) -> TaskScore:
    """One agent's score on one task: the cost of all its usable runs and their median time.

    A free model's run costs nothing. The cost is None as soon as one run's cost is unknown.
    """
    if other := [item.run.run_id for item in runs if item.run.task_id != task_id]:
        raise ValueError(f"{other[0]} is not a run of {task_id}")
    usable = _usable(runs)
    costs = [0.0 if run.usage.cost_source == "free" else run.usage.cost_usd for run, _ in usable]
    return TaskScore.of(
        task_id,
        repo,
        [grading.verdict for _, grading in usable],
        None if None in costs else sum(c for c in costs if c is not None),
        median(run.wall_s for run, _ in usable) if usable else 0.0,
    )
