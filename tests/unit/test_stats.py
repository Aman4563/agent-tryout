import math
from collections.abc import Callable
from itertools import combinations, pairwise

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from tryout.stats.bootstrap import bootstrap, paired
from tryout.stats.passk import Interval, TaskScore, cost_per_resolved, pass1, pass_at_k


def score(
    c: int,
    n: int = 1,
    *,
    task: str = "t",
    repo: str = "a",
    cost: float | None = 1.0,
) -> TaskScore:
    return TaskScore(
        task_id=f"{repo}-{task}", repo=repo, n=n, c=c, unread=0, cost_usd=cost, wall_s=60.0
    )


def scores(solved: list[int], n: int = 1, *, repo: str = "a") -> list[TaskScore]:
    return [score(c, n, task=f"{i:03}", repo=repo) for i, c in enumerate(solved)]


def test_pass_at_k_matches_brute_force() -> None:
    for n in range(1, 9):
        for c in range(n + 1):
            for k in range(1, n + 1):
                picks = [any(run < c for run in pick) for pick in combinations(range(n), k)]
                assert pass_at_k(n, c, k) == pytest.approx(sum(picks) / len(picks))


@st.composite
def counts(draw: st.DrawFn) -> tuple[int, int]:
    n = draw(st.integers(1, 40))
    return n, draw(st.integers(0, n))


@given(counts())
def test_pass_at_k_grows_with_k_from_the_rate(nc: tuple[int, int]) -> None:
    n, c = nc
    values = [pass_at_k(n, c, k) for k in range(1, n + 1)]
    assert values[0] == c / n
    assert all(0 <= value <= 1 for value in values)
    assert all(a <= b + 1e-12 for a, b in pairwise(values))
    assert pass_at_k(n, 0, n) == 0
    assert pass_at_k(n, n, 1) == 1


def test_k_greater_than_n_raises() -> None:
    with pytest.raises(ValueError, match="k=4"):
        pass_at_k(3, 3, 4)


@pytest.mark.parametrize(("n", "c", "k"), [(3, 4, 1), (3, -1, 1), (3, 1, 0), (0, 0, 1)])
def test_impossible_counts_raise(n: int, c: int, k: int) -> None:
    with pytest.raises(ValueError, match="pass@k"):
        pass_at_k(n, c, k)


def test_a_score_cannot_hold_impossible_values() -> None:
    for bad in (
        {"c": 2},
        {"c": -1},
        {"n": -1, "c": -1},
        {"cost_usd": -1.0},
        {"cost_usd": math.nan},
    ):
        with pytest.raises(ValidationError):
            TaskScore.model_validate(score(1).model_dump() | bad)


def test_an_unread_run_never_counts_and_is_never_kept_quiet() -> None:
    known = score(1).model_dump()
    del known["unread"]
    with pytest.raises(ValidationError, match="unread"):
        TaskScore.model_validate(known)
    with pytest.raises(ValidationError, match="1 solved and 1 unread of 1"):
        TaskScore.model_validate({**known, "unread": 1})
    mixed = TaskScore.of("a-1", "a", ["solved", "unread", "not_solved", "unread"], 1.0, 60.0)
    assert (mixed.n, mixed.c, mixed.unread, pass1([mixed])) == (4, 1, 2, 0.25)


def test_pass1_weighs_tasks_not_runs() -> None:
    assert pass1([score(1, 1), score(0, 5)]) == 0.5


@pytest.mark.parametrize("stat", [pass1, cost_per_resolved])
def test_no_tasks_is_an_error(stat: Callable[[list[TaskScore]], float]) -> None:
    with pytest.raises(ValueError, match="no tasks"):
        stat([])


@pytest.mark.parametrize("stat", [pass1, cost_per_resolved])
def test_a_task_without_usable_runs_is_named(stat: Callable[[list[TaskScore]], float]) -> None:
    with pytest.raises(ValueError, match="a-empty"):
        stat([score(1), score(0, 0, task="empty")])


def test_cost_per_resolved() -> None:
    assert cost_per_resolved([score(2, 3, cost=3.0), score(0, 3, cost=1.0)]) == 2.0
    assert cost_per_resolved([score(1, cost=0.0)]) == 0.0


def test_cost_per_resolved_inf_when_none_resolved() -> None:
    assert cost_per_resolved([score(0), score(0)]) == math.inf


def test_a_missing_cost_is_named_not_counted_as_zero() -> None:
    with pytest.raises(ValueError, match="a-unknown"):
        cost_per_resolved([score(1), score(1, task="unknown", cost=None)])


def test_an_infinite_bound_survives_json() -> None:
    interval = Interval(point=2.0, lo=1.0, hi=math.inf)
    assert Interval.model_validate_json(interval.model_dump_json()) == interval


def test_bootstrap_deterministic_with_seed() -> None:
    data = scores([0, 1, 3, 2, 0, 1, 3], 3)
    interval = bootstrap(data, pass1, resamples=25)
    assert bootstrap(data[::-1], pass1, resamples=25) == interval
    others = [bootstrap(data, pass1, resamples=25, seed=seed) for seed in range(5)]
    assert any(other != interval for other in others)


@given(st.lists(st.integers(0, 5), min_size=2, max_size=30).filter(lambda c: len(set(c)) > 1))
def test_interval_contains_point(solved: list[int]) -> None:
    interval = bootstrap(scores(solved, 5), pass1, resamples=200)
    assert interval.lo <= interval.point <= interval.hi
    assert interval.lo < interval.hi


def test_equal_repo_weight() -> None:
    data = scores([1] * 10) + scores([0] * 40, repo="b")
    assert bootstrap(data, pass1, resamples=50).point == 0.5


def test_tasks_are_resampled_within_their_repo() -> None:
    """Drawn from one pool instead, the share of each repo would vary, and so would the cost."""
    data = [score(1, task=str(i), cost=1.0) for i in range(5)]
    data += [score(1, task=str(i), repo="b", cost=9.0) for i in range(5)]
    interval = bootstrap(data, cost_per_resolved, resamples=200)
    assert interval == Interval(point=5.0, lo=5.0, hi=5.0)


@pytest.mark.parametrize(("tasks", "half", "slack"), [(20, 0.22, 0.03), (60, 0.13, 0.02)])
def test_interval_width_matches_design(tasks: int, half: float, slack: float) -> None:
    interval = bootstrap(scores([0, 1] * (tasks // 2)), pass1)
    assert (interval.hi - interval.lo) / 2 == pytest.approx(half, abs=slack)


@pytest.mark.parametrize("solved", [[1] + [0] * 6, [1] * 2 + [0] * 5])
def test_an_infinite_cost_stays_infinite(solved: list[int]) -> None:
    """At least 2.5% of the resamples solve nothing, so the upper end is infinite, never NaN."""
    interval = bootstrap(scores(solved), cost_per_resolved, resamples=2000)
    assert interval.point == 7 / sum(solved)
    assert math.isfinite(interval.lo)
    assert interval.hi == math.inf


def test_one_repo_without_a_solved_run_makes_the_pooled_cost_infinite() -> None:
    data = scores([1] * 5) + scores([0] * 5, repo="b")
    assert bootstrap(data, cost_per_resolved, resamples=50).point == math.inf


def test_a_missing_cost_stops_the_interval_too() -> None:
    with pytest.raises(ValueError, match="a-unknown"):
        bootstrap([score(1), score(1, task="unknown", cost=None)], cost_per_resolved, resamples=50)


def test_a_task_listed_twice_is_refused() -> None:
    with pytest.raises(ValueError, match="a-t is listed twice"):
        bootstrap([score(1), score(0)], pass1, resamples=50)


@pytest.mark.parametrize("bad", [{"alpha": 0.0}, {"alpha": 1.0}, {"resamples": 0}])
def test_bootstrap_refuses_impossible_settings(bad: dict[str, float]) -> None:
    with pytest.raises(ValueError, match="alpha"):
        bootstrap(scores([0, 1]), pass1, **bad)  # type: ignore[arg-type]


def side(solved: list[int], n: int = 1, *, repo: str = "a", start: int = 0) -> dict[str, TaskScore]:
    ids = range(start, start + len(solved))
    return {
        s.task_id: s
        for s in (score(c, n, task=f"{i:03}", repo=repo) for i, c in zip(ids, solved, strict=True))
    }


def test_paired_identical_is_zero_and_not_distinguishable() -> None:
    a = side([0, 1, 2, 3, 3, 1, 0], 3)
    result = paired(a, a, resamples=200)
    assert (result.point, result.lo, result.hi) == (0, 0, 0)
    assert (result.wins, result.ties, result.losses, result.n_tasks) == (0, 7, 0, 7)
    assert not result.distinguishable
    assert result.p_value == 1.0
    assert result.wide.lo < 0 < result.wide.hi


def test_wins_ties_losses_counts() -> None:
    result = paired(side([3, 1, 0, 2], 3), side([0, 1, 2, 1], 3), resamples=50)
    assert (result.wins, result.ties, result.losses) == (2, 1, 1)
    assert result.point == pytest.approx((1 + 0 - 2 / 3 + 1 / 3) / 4)


def test_equal_rates_from_different_numbers_of_runs_tie() -> None:
    result = paired(side([1, 2], 2), side([2, 4], 4), resamples=50)
    assert (result.wins, result.ties, result.losses) == (0, 2, 0)


def test_three_wins_of_seven_are_too_few_to_tell() -> None:
    """The percentile interval leaves zero out, yet two equal agents do this 1 time in 4."""
    result = paired(side([1] * 3 + [0] * 4), side([0] * 7))
    assert result.lo > 0
    assert result.p_value == 0.25
    assert not result.distinguishable


@pytest.mark.parametrize(("wins", "distinguishable"), [(5, False), (6, True)])
def test_six_tasks_must_differ(wins: int, distinguishable: bool) -> None:
    result = paired(side([1] * wins), side([0] * wins), resamples=50)
    assert (result.lo, result.hi) == (1, 1)
    assert result.distinguishable is distinguishable
    assert paired(side([0] * wins), side([1] * wins), resamples=50).distinguishable is (
        distinguishable
    )


def test_a_stricter_alpha_needs_more_tasks() -> None:
    a, b = side([1] * 7), side([0] * 7)
    assert paired(a, b, resamples=50).distinguishable
    assert not paired(a, b, resamples=50, alpha=0.01).distinguishable


def test_six_wins_and_a_loss_are_not_enough() -> None:
    """The percentile interval leaves zero out, yet equal agents do this 1 time in 8."""
    result = paired(side([1] * 6 + [0]), side([0] * 6 + [1]))
    assert result.lo > 0
    assert result.p_value == 0.125
    assert not result.distinguishable


def test_rounding_does_not_make_a_difference() -> None:
    """0.2 + 0.4 - 0.6 is 6e-17 in floating point, so an end at zero can come out above it."""
    a, b = side([1, 2] * 6 + [0], 5), side([0] * 12 + [3], 5)
    results = [paired(a, b, resamples=25, seed=seed) for seed in range(300)]
    assert results[0].p_value < 0.05
    almost_zero = [result for result in results if 0 < result.lo < 1e-9]
    assert almost_zero
    assert not any(result.distinguishable for result in almost_zero)


def test_tasks_only_one_side_ran_are_listed() -> None:
    a = side([1, 0, 1]) | side([0, 0], 0, start=3)
    b = side([1, 1, 0], start=1) | side([0], 0, start=4)
    result = paired(a, b, resamples=50)
    assert result.n_tasks == 2
    assert result.only_a == ["a-000"]
    assert result.only_b == ["a-003"]
    assert result.neither == ["a-004"]


def test_paired_gives_each_repo_equal_weight() -> None:
    a = side([1] * 2) | side([0] * 8, repo="b")
    b = side([0] * 2) | side([0] * 8, repo="b")
    assert paired(a, b, resamples=50).point == 0.5


def test_no_shared_task_is_an_error() -> None:
    with pytest.raises(ValueError, match="no task"):
        paired(side([1]), side([1], start=1))


def test_the_two_sides_must_mean_the_same_task() -> None:
    a = {"x": score(1)}
    with pytest.raises(ValueError, match="x"):
        paired(a, a)
    here, there = side([1]), side([1])
    there["a-000"] = there["a-000"].model_copy(update={"repo": "b"})
    with pytest.raises(ValueError, match="a-000"):
        paired(here, there)
