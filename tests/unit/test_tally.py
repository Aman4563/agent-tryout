"""From graded runs to counts and scores."""

from __future__ import annotations

from typing import Any

import pytest

from tests.unit import factories
from tryout.schema import Grading, Reading, RunRecord
from tryout.stats.tally import GradedRun, tally, task_score


def graded(sample: int = 1, verdict: str = "solved", attempt: int = 1, **changes: Any) -> GradedRun:
    exit_ = changes.pop("exit", "ok")
    cost = changes.pop("cost", 0.5)
    source = changes.pop("cost_source", "cli")
    wall = changes.pop("wall_s", 60.0)
    rid = f"click-1.c.s{sample}.a{attempt}"
    base = factories.run_record()
    run = RunRecord.model_validate(
        base.model_dump()
        | {"run_id": rid, "task_id": "click-1", "config_id": "c", "sample": sample,
           "attempt": attempt, "exit": exit_, "wall_s": wall,
           "usage": base.usage.model_dump() | {"cost_usd": cost, "cost_source": source}}
    )  # fmt: skip
    if exit_ in ("harness_error", "rate_limited", "auth_failed"):
        return GradedRun(run, None)
    grading = Grading.model_validate(
        factories.grading().model_dump()
        | {"run_id": rid, "verdict": verdict, "gates": [], "reading": None,
           "review": ["odd"] if verdict == "unread" else [],
           "failure_mode": {"solved": "resolved", "unread": "unread"}.get(verdict, "incomplete")}
        | changes
    )  # fmt: skip
    return GradedRun(run, grading)


def test_unread_and_unstable_are_counted_apart() -> None:
    found = tally(
        [graded(1), graded(2, "unread"), graded(3, "not_solved", unstable=True), graded(4)]
    )
    assert (found.runs, found.solved, found.not_solved, found.unread) == (4, 2, 1, 1)
    assert (found.unstable, found.not_counted) == (1, 0)


def test_a_read_result_counts_as_it_was_read() -> None:
    item = graded(1, "unread")
    assert item.grading is not None
    read = item.grading.read(
        Reading(by="someone", on=factories.T0.date(), reason="fine", verdict="solved")
    )
    assert tally([GradedRun(item.run, read)]).solved == 1


@pytest.mark.parametrize(
    "exit_", ["harness_error", "rate_limited", "auth_failed", "provider_failed"]
)
def test_a_run_that_is_not_the_agents_doing_is_not_counted(exit_: str) -> None:
    found = tally([graded(1, exit=exit_), graded(1, attempt=2)])
    assert (found.runs, found.solved, found.not_counted) == (1, 1, 1)


def test_a_run_that_was_given_back_is_not_counted() -> None:
    first = graded(1, exit="out_of_budget")
    given = first.run.model_copy(update={"given_back": "the provider failed"})
    found = tally([GradedRun(given, None), graded(1, "not_solved", 2, exit="out_of_budget")])
    assert (found.runs, found.not_solved, found.not_counted) == (1, 1, 1)


def test_a_grading_that_blames_the_harness_is_not_counted() -> None:
    found = tally([graded(1, "not_solved", failure_mode="harness_error")])
    assert (found.runs, found.not_counted, found.unstable) == (0, 1, 0)


@pytest.mark.parametrize("exit_", ["ok", "timeout", "oom", "error"])
def test_an_ungraded_run_of_the_agent_is_refused(exit_: str) -> None:
    item = graded(1, exit=exit_)
    with pytest.raises(ValueError, match="has no grading"):
        tally([GradedRun(item.run, None)])


def test_two_usable_attempts_at_one_sample_are_refused() -> None:
    with pytest.raises(ValueError, match="more than one usable attempt"):
        tally([graded(1), graded(1, "not_solved", attempt=2)])


def test_the_same_sample_in_two_campaigns_is_two_runs() -> None:
    first = graded(1)
    other = first.run.model_copy(update={"campaign": "another"})
    assert tally([first, GradedRun(other, first.grading)]).runs == 2


def test_a_grading_of_another_run_is_refused() -> None:
    with pytest.raises(ValueError, match="belongs to"):
        tally([GradedRun(graded(1).run, graded(2).grading)])


def test_task_score_adds_cost_and_takes_the_median_time() -> None:
    score = task_score(
        "click-1",
        "click",
        [graded(1, wall_s=10), graded(2, "unread", wall_s=90), graded(3, wall_s=20)],
    )
    assert (score.n, score.c, score.unread, score.cost_usd, score.wall_s) == (3, 2, 1, 1.5, 20)


def test_task_score_of_an_unknown_cost_is_unknown() -> None:
    assert task_score("click-1", "click", [graded(1, cost=None)]).cost_usd is None


def test_a_free_run_costs_nothing() -> None:
    item = graded(1, cost=None, cost_source="free")
    assert task_score("click-1", "click", [item]).cost_usd == 0.0


def test_a_task_without_a_usable_run_scores_no_runs() -> None:
    score = task_score("click-1", "click", [graded(1, exit="harness_error")])
    assert (score.n, score.c, score.unread, score.wall_s) == (0, 0, 0, 0)


def test_task_score_refuses_another_tasks_run() -> None:
    with pytest.raises(ValueError, match="not a run of click-2"):
        task_score("click-2", "click", [graded(1)])
