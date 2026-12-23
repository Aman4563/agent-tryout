"""Simulate how often the intervals in ``tryout.stats`` hold the true value. No agent is involved.

    uv run python scripts/interval_coverage.py

It prints the tables of ``checks/m8-interval-coverage.md`` in about two minutes. The percentile
interval of a mean is computed exactly here, as if from endless resamples, by multiplying out the
distribution of the resampled sum; a unit test compares it with ``bootstrap``.
"""

from __future__ import annotations

from collections.abc import Iterator
from fractions import Fraction
from functools import cache

import numpy as np
from numpy.typing import NDArray

from tryout.stats.bootstrap import tasks_that_must_differ
from tryout.stats.passk import TaskScore
from tryout.stats.wilson import (
    cost_by_rate,
    difference_interval,
    rate_interval,
    sign_flip_p,
    wilson,
)

Ints = NDArray[np.int64]
Floats = NDArray[np.float64]

SEED = 4563
DATASETS = 20_000
SLOW_DATASETS = 2_000  # where every data set is resampled for real
RESAMPLES = 2_000
TASKS = (7, 14, 20, 40)
RATES = (0.1, 0.5, 0.9)
RUNS: dict[str, tuple[int, int]] = {"1": (1, 1), "3": (3, 3), "5": (5, 5), "3 to 5": (3, 5)}
GRID = 60  # every share of 1, 3, 4 or 5 runs is a whole number of sixtieths
EPS = 1e-9

# How the chance of solving varies between tasks, always with the same mean.
MODELS = {
    "same": "every task has the same chance",
    "varied": "the chance varies between tasks (beta, half of the variance possible)",
    "fixed": "a task is solved in every run or in none",
}


def chances(rng: np.random.Generator, model: str, rate: float, shape: tuple[int, int]) -> Floats:
    if model == "same":
        return np.full(shape, rate)
    if model == "varied":
        return rng.beta(rate, 1 - rate, shape)
    return (rng.random(shape) < rate).astype(float)


def shares(rng: np.random.Generator, solve: Floats, runs: tuple[int, int]) -> Ints:
    """The share of runs that solved each task, in sixtieths."""
    n = rng.integers(runs[0], runs[1] + 1, solve.shape)
    return rng.binomial(n, solve) * (GRID // n)


def percentile_ends(values: Ints, alpha: float = 0.05) -> tuple[Floats, Floats]:
    """The percentile interval of the mean of each row of whole numbers from 0 up."""
    step = int(np.gcd.reduce(values, axis=None)) or 1
    values = values // step
    tasks = values.shape[1]
    size = int(values.max()) * tasks + 1
    size += size % 2
    lows, highs = [], []
    for start in range(0, len(values), 500):
        part = values[start : start + 500]
        odds = np.zeros((len(part), size))
        np.add.at(odds, (np.arange(len(part))[:, None], part), 1 / tasks)
        total = np.fft.irfft(np.fft.rfft(odds, axis=1) ** tasks, size, axis=1).cumsum(axis=1)
        lows.append((total >= alpha / 2 - EPS).argmax(axis=1))
        highs.append((total >= 1 - alpha / 2 - EPS).argmax(axis=1))
    return np.concatenate(lows) * step / tasks, np.concatenate(highs) * step / tasks


@cache
def _wilson(total: int, tasks: int) -> tuple[float, float]:
    interval = wilson(total / (GRID * tasks), tasks)
    return interval.lo, interval.hi


@cache
def _wide(total: int, tasks: int) -> tuple[float, float]:
    interval = difference_interval([[total / (GRID * tasks)] * tasks])
    return interval.lo, interval.hi


@cache
def _p_value(row: tuple[int, ...]) -> float:
    return sign_flip_p([[Fraction(value, GRID) for value in row]])


def percent(hits: NDArray[np.bool_]) -> str:
    return f"{100 * hits.mean():.1f}" if len(hits) else "-"


def table(header: list[str], rows: Iterator[list[str]]) -> None:
    print("| " + " | ".join(header) + " |")
    print("|" + "---|" * len(header))
    for row in rows:
        print("| " + " | ".join(row) + " |", flush=True)
    print()


def rates(rng: np.random.Generator, model: str) -> Iterator[list[str]]:
    for tasks in TASKS:
        for rate in RATES:
            old, new, widths = [], [], [0.0, 0.0]
            agree = ""
            for name, runs in RUNS.items():
                data = shares(rng, chances(rng, model, rate, (DATASETS, tasks)), runs)
                lo, hi = (end / GRID for end in percentile_ends(data))
                ends = np.array([_wilson(int(t), tasks) for t in data.sum(axis=1)])
                old.append(percent((lo <= rate + EPS) & (hi >= rate - EPS)))
                new.append(percent((ends[:, 0] <= rate) & (ends[:, 1] >= rate)))
                if name == "3":
                    widths = [float((hi - lo).mean()), float((ends[:, 1] - ends[:, 0]).mean())]
                    agree = percent(data.min(axis=1) == data.max(axis=1))
            shown = [f"{100 * width:.0f}" for width in widths]
            yield [str(tasks), f"{rate}", *old, *new, agree, *shown]


def agents(
    rng: np.random.Generator, model: str, a: float, b: float, shape: tuple[int, int]
) -> tuple[Floats, Floats]:
    """Chances of two agents: "same" for every task, or "separate" easy and hard tasks for each."""
    model = "varied" if model == "separate" else model
    return chances(rng, model, a, shape), chances(rng, model, b, shape)


def comparisons(rng: np.random.Generator) -> Iterator[list[str]]:
    """The least favourable of the cases on each line; the two powers are a range."""
    equal = [(model, r, r) for model in ("same", "separate") for r in (0.1, 0.5)]
    unequal = [(model, 0.7, 0.3) for model in ("same", "separate")]
    for runs in ((1, 1), (3, 3), (5, 3)):
        for tasks in (6, *TASKS):
            wrong, power, held = [], [], []
            for model, a, b in equal + unequal:
                solve_a, solve_b = agents(rng, model, a, b, (DATASETS // 4, tasks))
                diff = shares(rng, solve_a, (runs[0],) * 2) - shares(rng, solve_b, (runs[1],) * 2)
                lo, hi = (end / GRID - 1 for end in percentile_ends(diff + GRID))
                apart = (lo > EPS) | (hi < -EPS)
                enough = apart & ((diff != 0).sum(axis=1) >= tasks_that_must_differ())
                rare = np.array([_p_value(tuple(sorted(row.tolist()))) for row in diff]) <= 0.05
                found = [100 * hits.mean() for hits in (apart, enough, enough & rare)]
                (wrong if a == b else power).append(found)
                wide = np.array([_wide(int(t), tasks) for t in diff.sum(axis=1)])
                holds = [(lo, hi), (wide[:, 0], wide[:, 1])]
                gap = a - b
                held.append([100 * ((x <= gap + EPS) & (y >= gap - EPS)).mean() for x, y in holds])
            yield [
                f"{runs[0]} and {runs[1]}",
                str(tasks),
                *(f"{worst:.1f}" for worst in np.max(wrong, axis=0)),
                *(
                    f"{low:.0f} to {high:.0f}"
                    for low, high in zip(
                        np.min(power, axis=0)[1:], np.max(power, axis=0)[1:], strict=True
                    )
                ),
                *(f"{least:.1f}" for least in np.min(held, axis=0)),
            ]


def pooled(rng: np.random.Generator) -> Iterator[list[str]]:
    """Two repos with equal weight, 3 runs of each task."""
    for sizes in ((7, 7), (7, 20)):
        for pair in ((0.1, 0.1), (0.5, 0.5), (0.1, 0.9)):
            truth = sum(pair) / 2
            old, new = [], []
            for _ in range(SLOW_DATASETS):
                scores: list[TaskScore] = []
                means = np.zeros(RESAMPLES)
                for name, tasks, rate in zip("ab", sizes, pair, strict=True):
                    solved = rng.binomial(3, chances(rng, "varied", rate, (1, tasks))[0])
                    scores += [
                        TaskScore(task_id=f"{i}", repo=name, n=3, c=c, cost_usd=None, wall_s=0)
                        for i, c in enumerate(solved.tolist())
                    ]
                    means += solved[rng.integers(tasks, size=(RESAMPLES, tasks))].mean(axis=1) / 6
                lo, hi = np.quantile(means, (0.025, 0.975))
                old.append(lo <= truth + EPS and hi >= truth - EPS)
                interval = rate_interval(scores)
                new.append(interval.lo <= truth <= interval.hi)
            yield [
                f"{sizes[0]} and {sizes[1]}",
                f"{pair[0]} and {pair[1]}",
                percent(np.array(old)),
                percent(np.array(new)),
            ]


def costs(rng: np.random.Generator) -> Iterator[list[str]]:
    """3 runs of each task; a run costs about $1, varies a lot, and 50% more when it fails."""
    for model in ("varied", "fixed"):
        for tasks in TASKS:
            for rate in RATES:
                truth = (1 + 0.5 * (1 - rate)) / rate
                old, new, endless = [], [], []
                for _ in range(SLOW_DATASETS):
                    solve = chances(rng, model, rate, (1, tasks))[0]
                    won = rng.random((3, tasks)) < solve
                    spend = rng.lognormal(-0.32, 0.8, (3, tasks)) * np.where(won, 1, 1.5)
                    solved, cost = won.sum(axis=0), spend.sum(axis=0)
                    picks = rng.integers(tasks, size=(RESAMPLES, tasks))
                    with np.errstate(divide="ignore"):
                        ratio = np.sort(cost[picks].sum(axis=1) / solved[picks].sum(axis=1))
                    cut = int(RESAMPLES * 0.025)
                    old.append(ratio[cut] <= truth <= ratio[-1 - cut])
                    interval = cost_by_rate(
                        [
                            TaskScore(task_id=f"{i}", repo="a", n=3, c=c, cost_usd=usd, wall_s=0)
                            for i, (c, usd) in enumerate(
                                zip(solved.tolist(), cost.tolist(), strict=True)
                            )
                        ]
                    )
                    # As cost_interval does, but with the resamples from above.
                    lo, hi = min(ratio[cut], interval.lo), max(ratio[-1 - cut], interval.hi)
                    new.append(lo <= truth <= hi)
                    endless.append(solved.sum() == 0)
                yield [
                    model,
                    str(tasks),
                    f"{rate}",
                    percent(np.array(old)),
                    percent(np.array(new)),
                    percent(np.array(endless)),
                ]


def main() -> None:
    rng = np.random.default_rng(SEED)
    for model, meaning in MODELS.items():
        print(f"Rate, {model}: {meaning}\n")
        header = ["Tasks", "True rate"]
        header += [f"P {runs}" for runs in RUNS] + [f"W {runs}" for runs in RUNS]
        header += ["All agree", "P width", "W width"]
        table(header, rates(rng, model))
    header = ["Runs", "Tasks", "Wrong: interval", "Wrong: and 6 differ", "Wrong: and p <= 0.05"]
    header += ["Found: 6 differ", "Found: and p <= 0.05", "P holds", "Wide holds"]
    table(header, comparisons(rng))
    table(["Tasks", "True rates", "P", "W"], pooled(rng))
    table(["Model", "Tasks", "True rate", "P", "Wider of the two", "None solved"], costs(rng))


if __name__ == "__main__":
    main()
