"""Intervals that hold with few tasks, and an exact test for two agents.

A task counts as one observation, however often it was run: more runs say more about that task,
not about the next one. That is the Wilson score interval with the number of tasks as its sample
size. A mean of values between 0 and 1 varies at most as much as that of yes-or-no results with
the same mean, so the interval is somewhat too wide, not too narrow, when runs of a task disagree.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Sequence
from fractions import Fraction
from statistics import NormalDist

from tryout.stats.passk import Interval, TaskScore, by_repo, check_scores, cost_per_resolved, pass1


def wilson(rate: float, size: float, alpha: float = 0.05) -> Interval:
    z2 = NormalDist().inv_cdf(1 - alpha / 2) ** 2
    middle = (rate + z2 / (2 * size)) / (1 + z2 / size)
    half = math.sqrt(z2 * (rate * (1 - rate) / size + z2 / (4 * size**2))) / (1 + z2 / size)
    # Rounding must not push an end past the rate, nor past 0 or 1.
    return Interval(
        point=rate,
        lo=min(rate, middle - half) if rate > 0 else 0.0,
        hi=max(rate, middle + half) if rate < 1 else 1.0,
    )


def _pool(parts: Sequence[Interval]) -> Interval:
    """The mean of independent estimates. Their distances to each end add up as squares."""
    point = math.fsum(part.point for part in parts) / len(parts)
    below = math.hypot(*(part.point - part.lo for part in parts)) / len(parts)
    above = math.hypot(*(part.hi - part.point for part in parts)) / len(parts)
    return Interval(point=point, lo=point - below, hi=point + above)


def rate_interval(scores: Sequence[TaskScore], *, alpha: float = 0.05) -> Interval:
    """pass@1 with every repo weighted equally, and an interval that always has a width."""
    check_scores(scores)
    return _pool([wilson(pass1(tasks), len(tasks), alpha) for tasks in by_repo(scores)])


def cost_by_rate(scores: Sequence[TaskScore], *, alpha: float = 0.05) -> Interval:
    """Cost per solved run, if the spend per run is known and only the solve rate is uncertain.

    After no solved run at all, ``lo`` still says what is ruled out. The spend does vary, so at
    high rates this alone is far too narrow: ``cost_interval`` uses it together with resampling.
    Tasks with more runs weigh more, in the cost as in the interval. The ends of several repos
    are averaged, which is too wide rather than too narrow.
    """
    check_scores(scores)
    parts: list[Interval] = []
    for tasks in by_repo(scores):
        point = cost_per_resolved(tasks)
        runs = sum(s.n for s in tasks)
        per_run = math.fsum(s.cost_usd or 0.0 for s in tasks) / runs
        size = runs**2 / sum(s.n**2 for s in tasks)  # the number of tasks if all ran equally often
        rate = wilson(sum(s.c for s in tasks) / runs, size, alpha)
        hi = per_run / rate.lo if rate.lo > 0 else math.inf
        parts.append(Interval(point=point, lo=per_run / rate.hi, hi=hi))
    return Interval(
        point=math.fsum(part.point for part in parts) / len(parts),
        lo=math.fsum(part.lo for part in parts) / len(parts),
        hi=math.fsum(part.hi for part in parts) / len(parts),
    )


def difference_interval(groups: Sequence[Sequence[float]], *, alpha: float = 0.05) -> Interval:
    """The mean of differences between -1 and 1, one group per repo. Wide when many tasks tie."""
    pooled = _pool(
        [wilson((1 + math.fsum(group) / len(group)) / 2, len(group), alpha) for group in groups]
    )
    return Interval(point=2 * pooled.point - 1, lo=2 * pooled.lo - 1, hi=2 * pooled.hi - 1)


def sign_flip_p(groups: Sequence[Sequence[Fraction]]) -> float:
    """How often equal agents would differ, on average, by at least this much either way.

    If the two agents are equally good at a task, swapping their results on it changes nothing.
    So every choice of signs for the differences is equally likely, and all are counted. This
    is exact when both ran a task equally often, and close to it otherwise.
    """
    shares = [value / len(group) for group in groups for value in group if value]
    scale = math.lcm(*(share.denominator for share in shares))
    steps = [int(share * scale) for share in shares]
    ways: dict[int, int] = {0: 1}
    for step in steps:
        after: defaultdict[int, int] = defaultdict(int)
        for total, count in ways.items():
            after[total + step] += count
            after[total - step] += count
        ways = after
    seen = abs(sum(steps))
    return sum(count for total, count in ways.items() if abs(total) >= seen) / (1 << len(steps))
