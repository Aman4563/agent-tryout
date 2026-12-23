"""How often an agent solves a task, and what a solved task costs."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Sequence
from functools import lru_cache
from typing import Self

from pydantic import ConfigDict, Field, model_validator

from tryout.schema import Strict, Verdict


class TaskScore(Strict):
    """One agent's usable runs on one task. ``n`` is 0 when none of its runs was usable.

    ``unread`` has no default: whoever builds a score has to say how many of its runs pass the
    tests and wait for a person. They are among ``n`` and never among ``c``."""

    task_id: str
    repo: str
    n: int = Field(ge=0)
    c: int = Field(ge=0)  # the runs that solved the task
    unread: int = Field(ge=0)
    # The sum over the n runs; None if the cost of any of them is unknown.
    cost_usd: float | None = Field(ge=0, allow_inf_nan=False)
    wall_s: float = Field(ge=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def _solved_at_most_all(self) -> Self:
        if self.c + self.unread > self.n:
            raise ValueError(f"{self.c} solved and {self.unread} unread of {self.n} runs")
        return self

    @classmethod
    def of(
        cls,
        task_id: str,
        repo: str,
        verdicts: Sequence[Verdict],
        cost_usd: float | None,
        wall_s: float,
    ) -> Self:
        """The score of runs with these verdicts."""
        solved, unread = verdicts.count("solved"), verdicts.count("unread")
        return cls(task_id=task_id, repo=repo, n=len(verdicts), c=solved, unread=unread,
                   cost_usd=cost_usd, wall_s=wall_s)  # fmt: skip


class Interval(Strict):
    # An infinite bound is written as "Infinity"; the default would write null.
    model_config = ConfigDict(extra="forbid", ser_json_inf_nan="strings")

    point: float
    lo: float
    hi: float


@lru_cache(maxsize=4096)
def pass_at_k(n: int, c: int, k: int) -> float:
    """The chance that at least one of ``k`` runs, picked from ``n`` with ``c`` solved, solved it.

    This is ``1 - C(n-c, k) / C(n, k)``, computed as a product (Chen et al. 2021).
    """
    if not (0 <= c <= n and 1 <= k <= n):
        raise ValueError(f"pass@k is undefined for n={n}, c={c}, k={k}")
    if k == 1:
        return c / n  # exact, so that equal rates compare equal
    if n - c < k:
        return 1.0
    return 1.0 - math.prod(1.0 - k / i for i in range(n - c + 1, n + 1))


def check_scores(scores: Sequence[TaskScore]) -> None:
    """Refuse an empty list and tasks without a usable run, which have no rate to average."""
    if not scores:
        raise ValueError("no tasks to score")
    if empty := sorted({s.task_id for s in scores if s.n == 0}):
        raise ValueError(f"no usable runs for {', '.join(empty)}")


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


def pass1(scores: Sequence[TaskScore]) -> float:
    """The mean over tasks of the share of runs that solved it: each task counts the same."""
    check_scores(scores)
    return math.fsum(pass_at_k(s.n, s.c, 1) for s in scores) / len(scores)


def cost_per_resolved(scores: Sequence[TaskScore]) -> float:
    """Everything spent, failures included, per solved run; ``inf`` when nothing was solved.

    A task without a known cost raises ``ValueError``: leaving it out would keep its solved runs
    or lose its failures, and counting it as free would make the agent look cheaper.
    """
    check_scores(scores)
    if unknown := sorted({s.task_id for s in scores if s.cost_usd is None}):
        raise ValueError(f"no known cost for {', '.join(unknown)}")
    solved = sum(s.c for s in scores)
    spent = math.fsum(s.cost_usd for s in scores if s.cost_usd is not None)
    return spent / solved if solved else math.inf
