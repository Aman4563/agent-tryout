"""Percentile intervals from resampled tasks, and comparisons of two agents task by task.

With few tasks these intervals are too narrow, and they have no width at all when every task
agrees; ``checks/m8-interval-coverage.md`` has the numbers and ``wilson.py`` the alternative.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable, Sequence

import numpy as np

from tryout.config import BOOTSTRAP_SEED
from tryout.stats.passk import Interval, TaskScore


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


def by_repo(scores: Sequence[TaskScore]) -> list[list[TaskScore]]:
    """The tasks of each repo, in a fixed order. A task listed twice raises ``ValueError``."""
    groups: defaultdict[str, dict[str, TaskScore]] = defaultdict(dict)
    for score in sorted(scores, key=lambda s: (s.repo, s.task_id)):
        if score.task_id in groups[score.repo]:
            raise ValueError(f"{score.task_id} is listed twice")
        groups[score.repo][score.task_id] = score
    if not groups:
        raise ValueError("no tasks to score")
    return [list(group.values()) for group in groups.values()]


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
