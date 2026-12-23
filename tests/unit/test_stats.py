import math
from collections.abc import Callable
from itertools import combinations, pairwise

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from tryout.stats.passk import Interval, TaskScore, cost_per_resolved, pass1, pass_at_k


def score(
    c: int,
    n: int = 1,
    *,
    task: str = "t",
    repo: str = "a",
    cost: float | None = 1.0,
) -> TaskScore:
    return TaskScore(task_id=f"{repo}-{task}", repo=repo, n=n, c=c, cost_usd=cost, wall_s=60.0)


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
