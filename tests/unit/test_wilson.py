"""Intervals that hold with few tasks, and the exact test of two agents."""

import math
import runpy
from fractions import Fraction
from itertools import product
from pathlib import Path

import numpy as np
import pytest
from hypothesis import given
from hypothesis import strategies as st

from tests.unit.test_stats import score, scores
from tryout.stats.bootstrap import bootstrap, cost_interval
from tryout.stats.passk import cost_per_resolved, pass1
from tryout.stats.wilson import cost_by_rate, difference_interval, rate_interval, sign_flip_p

ROOT = Path(__file__).resolve().parents[2]


def test_the_known_wilson_values() -> None:
    """For 7 of 7 the lower end is n / (n + z^2); 5 of 10 is a textbook example."""
    alone = rate_interval(scores([1] * 7))
    assert (alone.point, alone.hi) == (1.0, 1.0)
    assert alone.lo == pytest.approx(7 / (7 + 1.959964**2), abs=1e-6)
    half = rate_interval(scores([0, 1] * 5))
    assert (half.lo, half.hi) == pytest.approx((0.2366, 0.7634), abs=1e-4)


@given(st.lists(st.integers(0, 5), min_size=1, max_size=30))
def test_a_rate_interval_always_has_width_and_holds_the_point(solved: list[int]) -> None:
    data = scores(solved, 5)
    interval = rate_interval(data)
    assert interval.point == pass1(data)
    assert 0 <= interval.lo <= interval.point <= interval.hi <= 1
    assert interval.hi - interval.lo > 0.1


def test_more_runs_of_the_same_tasks_do_not_narrow_the_interval() -> None:
    assert rate_interval(scores([0, 1] * 5)) == rate_interval(scores([0, 5] * 5, 5))


def test_repos_count_equally_and_agreeing_tasks_still_leave_doubt() -> None:
    interval = rate_interval(scores([1] * 10) + scores([0] * 40, repo="b"))
    assert interval.point == 0.5
    solved, failed = rate_interval(scores([1] * 10)), rate_interval(scores([0] * 40))
    assert interval.lo == pytest.approx(0.5 - (1 - solved.lo) / 2)
    assert interval.hi == pytest.approx(0.5 + failed.hi / 2)
    both = rate_interval(scores([0, 1] * 5) + scores([0, 1] * 5, repo="b"))
    alone = rate_interval(scores([0, 1] * 5))
    assert both.hi - 0.5 == pytest.approx((alone.hi - 0.5) / math.sqrt(2))


def test_a_task_without_runs_is_refused() -> None:
    for function in (rate_interval, cost_interval):
        with pytest.raises(ValueError, match="a-empty"):
            function([score(1), score(0, 0, task="empty")])


def test_nothing_solved_gives_a_lower_end_for_the_cost() -> None:
    """The rate could be as high as 35% after 0 of 7, so a solve may cost as little as $2.82."""
    interval = cost_interval(scores([0] * 7))
    assert interval.point == interval.hi == math.inf
    assert interval.lo == pytest.approx((7 + 1.959964**2) / 1.959964**2, abs=1e-5)


def test_a_free_agent_that_solves_nothing() -> None:
    interval = cost_interval([score(0, task=str(i), cost=0.0) for i in range(7)])
    assert (interval.point, interval.lo, interval.hi) == (math.inf, 0.0, math.inf)


def test_a_cost_interval_holds_the_cost_with_uneven_runs() -> None:
    data = [score(1, 1, cost=1.0), score(2, 5, task="u", cost=9.0), score(0, 2, task="v", cost=3.0)]
    interval = cost_interval(data)
    assert interval.point == cost_per_resolved(data)
    assert interval.lo < interval.point < interval.hi


def test_a_cost_interval_also_shows_how_much_the_spend_varies() -> None:
    data = [score(1, task=str(i), cost=10.0**i) for i in range(5)]
    drawn, interval = bootstrap(data, cost_per_resolved), cost_interval(data)
    assert interval.lo == drawn.lo < cost_by_rate(data).lo
    assert interval.hi == drawn.hi > cost_by_rate(data).hi


def test_a_cost_interval_also_shows_how_little_a_few_solves_say() -> None:
    data = scores([1] * 7)
    drawn, interval = bootstrap(data, cost_per_resolved), cost_interval(data)
    assert (drawn.lo, drawn.hi) == (1, 1)
    assert interval.hi == pytest.approx((7 + 1.959964**2) / 7, abs=1e-6)


def test_many_runs_of_one_task_do_not_count_as_many_tasks() -> None:
    even = cost_by_rate([score(1, 2, cost=2.0), score(1, 2, task="u", cost=2.0)])
    uneven = cost_by_rate([score(1, 2, cost=2.0), score(50, 100, task="u", cost=100.0)])
    assert uneven.point == even.point == 2.0
    assert uneven.lo < even.lo
    assert uneven.hi > even.hi


def test_a_cost_interval_needs_every_cost() -> None:
    with pytest.raises(ValueError, match="a-unknown"):
        cost_interval([score(1), score(1, task="unknown", cost=None)])


def test_a_difference_interval_of_ties_has_width() -> None:
    interval = difference_interval([[0.0] * 7])
    assert interval.point == 0
    assert interval.lo == pytest.approx(-interval.hi)
    assert interval.hi > 0.5


differences = st.lists(st.integers(-3, 3), min_size=1, max_size=8)


@given(differences)
def test_sign_flip_matches_brute_force(values: list[int]) -> None:
    total = abs(sum(values))
    flips = [
        abs(sum(s * v for s, v in zip(signs, values, strict=True)))
        for signs in product((1, -1), repeat=len(values))
    ]
    expected = sum(flip >= total for flip in flips) / len(flips)
    assert sign_flip_p([[Fraction(v, 3) for v in values]]) == pytest.approx(expected)


def test_sign_flip_weighs_repos_equally() -> None:
    """One task of a repo with one counts as much as both tasks of a repo with two."""
    one, tie = Fraction(1), Fraction(0)
    assert sign_flip_p([[one], [-one, -one]]) == 1.0
    assert sign_flip_p([[one], [one, one]]) == 0.25
    assert sign_flip_p([[one], [-one, tie]]) == 0.5 * 2
    assert sign_flip_p([[one], [one, -one]]) == 0.75
    assert sign_flip_p([[tie], [tie, tie]]) == 1.0


def test_the_simulated_interval_is_the_one_from_resampling() -> None:
    script = runpy.run_path(str(ROOT / "scripts" / "interval_coverage.py"))
    for solved in ([0, 1, 3, 2, 0, 1, 3], [1] * 7, [0] * 13 + [3]):
        drawn = bootstrap(scores(solved, 3), pass1)
        lo, hi = script["percentile_ends"](np.array([solved]) * (script["GRID"] // 3))
        # Chance can move an end by one step of the grid of possible means.
        step = 1 / (3 * len(solved)) + 1e-9
        assert lo[0] / script["GRID"] == pytest.approx(drawn.lo, abs=step)
        assert hi[0] / script["GRID"] == pytest.approx(drawn.hi, abs=step)
