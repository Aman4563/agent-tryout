"""Percentile intervals from resampled tasks, and comparisons of two agents task by task.

With few tasks these intervals are too narrow, and they have no width at all when every task
agrees; ``checks/m8-interval-coverage.md`` has the numbers and ``wilson.py`` the alternative.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from fractions import Fraction

import numpy as np

from tryout.config import BOOTSTRAP_SEED
from tryout.stats.passk import Interval, TaskScore, by_repo, cost_per_resolved
from tryout.stats.wilson import cost_by_rate, difference_interval, sign_flip_p


def _percentile[T](
    groups: Sequence[Sequence[T]],
    stat: Callable[[list[T]], float],
    *,
    resamples: int,
    seed: int,
    alpha: float,
) -> Interval:
    """Resample within each group; the statistic is the mean of the groups' own statistics."""
    if not (0 < alpha < 1 and resamples >= 1):
        raise ValueError(f"alpha={alpha} must be between 0 and 1, resamples={resamples} at least 1")
    rng = np.random.default_rng(seed)
    point = math.fsum(stat(list(group)) for group in groups) / len(groups)
    draws = [rng.integers(len(g), size=(resamples, len(g))).tolist() for g in groups]
    means = sorted(
        math.fsum(
            stat([group[i] for i in draw[r]]) for group, draw in zip(groups, draws, strict=True)
        )
        / len(groups)
        for r in range(resamples)
    )
    # A sorted value on each side, not one between two: inf - inf would give NaN.
    cut = int(resamples * alpha / 2)
    return Interval(point=point, lo=means[cut], hi=means[resamples - 1 - cut])


def bootstrap(
    scores: list[TaskScore],
    stat: Callable[[list[TaskScore]], float],
    *,
    resamples: int = 10_000,
    seed: int = BOOTSTRAP_SEED,
    alpha: float = 0.05,
) -> Interval:
    """``stat`` for each repo, averaged with equal weight, and its percentile interval."""
    return _percentile(by_repo(scores), stat, resamples=resamples, seed=seed, alpha=alpha)


def cost_interval(
    scores: list[TaskScore],
    *,
    resamples: int = 10_000,
    seed: int = BOOTSTRAP_SEED,
    alpha: float = 0.05,
) -> Interval:
    """Cost per solved run, with the wider end of two intervals on each side.

    Resampling misses how little is known when few or no runs solved a task, and the interval
    from the solve rate misses how much the spend varies.
    """
    drawn = bootstrap(scores, cost_per_resolved, resamples=resamples, seed=seed, alpha=alpha)
    rate = cost_by_rate(scores, alpha=alpha)
    return Interval(point=drawn.point, lo=min(drawn.lo, rate.lo), hi=max(drawn.hi, rate.hi))


class Paired(Interval):
    """How much more often ``a`` solves a task than ``b``, over the tasks that both ran."""

    wins: int
    ties: int
    losses: int
    n_tasks: int
    distinguishable: bool
    p_value: float  # from sign_flip_p; holds with few tasks, where lo and hi do not
    wide: Interval  # from difference_interval; has a width even when every task ties
    # Tasks left out, because one side or both have no usable run on them.
    only_a: list[str]
    only_b: list[str]
    neither: list[str]


def tasks_that_must_differ(alpha: float = 0.05) -> int:
    """The fewest tasks with a winner that can tell two agents apart.

    Equal agents give all m such tasks to the same side with a chance of 2 / 2**m, so below this
    number no result is rarer than ``alpha``. For 5% it is 6.
    """
    return math.ceil(math.log2(2 / alpha))


def paired(
    a: dict[str, TaskScore],
    b: dict[str, TaskScore],
    *,
    resamples: int = 10_000,
    seed: int = BOOTSTRAP_SEED,
    alpha: float = 0.05,
) -> Paired:
    """Compare two agents on the tasks that both ran; no such task raises ``ValueError``.

    ``distinguishable`` needs an interval without zero and a ``p_value`` of at most ``alpha``,
    because with few tasks the interval leaves zero out too often. The second is out of reach
    with fewer than ``tasks_that_must_differ`` tasks that have a winner.
    """
    for task_id, score in [*a.items(), *b.items()]:
        if score.task_id != task_id:
            raise ValueError(f"{task_id} holds the score of {score.task_id}")
    ran_a = {task_id for task_id, score in a.items() if score.n}
    ran_b = {task_id for task_id, score in b.items() if score.n}
    both = ran_a & ran_b
    if not both:
        raise ValueError("no task has usable runs from both sides")
    if moved := sorted(t for t in both if a[t].repo != b[t].repo):
        raise ValueError(f"the two sides name different repos for {', '.join(moved)}")

    exact = [
        [Fraction(s.c, s.n) - Fraction(b[s.task_id].c, b[s.task_id].n) for s in tasks]
        for tasks in by_repo([a[t] for t in both])
    ]
    groups = [[float(difference) for difference in group] for group in exact]
    interval = _percentile(
        groups,
        lambda values: math.fsum(values) / len(values),
        resamples=resamples,
        seed=seed,
        alpha=alpha,
    )
    wins = sum(d > 0 for group in exact for d in group)
    losses = sum(d < 0 for group in exact for d in group)
    p_value = sign_flip_p(exact)
    # A mean of zero can come out as 1e-17.
    leaves_zero_out = interval.lo > 1e-9 or interval.hi < -1e-9
    return Paired(
        point=interval.point,
        lo=interval.lo,
        hi=interval.hi,
        wins=wins,
        ties=len(both) - wins - losses,
        losses=losses,
        n_tasks=len(both),
        distinguishable=leaves_zero_out and p_value <= alpha,
        p_value=p_value,
        wide=difference_interval(groups, alpha=alpha),
        only_a=sorted(ran_a - ran_b),
        only_b=sorted(ran_b - ran_a),
        neither=sorted((a.keys() | b.keys()) - ran_a - ran_b),
    )
