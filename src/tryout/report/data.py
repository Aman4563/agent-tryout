"""What the report says, as data: ``summary.json`` is ``ReportData``.

Every float in it is already rounded, and pages and figures are built from these values only, so
that two machines whose last bits differ write the same bytes.
"""

from __future__ import annotations

import math
from datetime import date

from pydantic import ConfigDict

from tryout.schema import Strict
from tryout.stats.passk import Interval


class ReportError(RuntimeError):
    """The report cannot be built honestly from what is there."""


class _Model(Strict):
    model_config = ConfigDict(extra="forbid", ser_json_inf_nan="strings")


class Price(Strict):
    match: str  # the start of a model id; the longest match is used
    input_per_m: float
    output_per_m: float
    cache_read_per_m: float
    cache_write_per_m: float
    source: str
    checked: date


class Label(_Model):
    agent: str
    cli_version: str
    model_id: str
    effort: str | None
    first_run_date: date | None
    last_run_date: date | None


class Row(_Model):
    """One agent over a set of tasks. ``solved``, ``not_solved`` and ``unread`` count runs."""

    n_tasks: int  # tasks with a usable run
    runs: int
    planned_runs: int  # on these tasks, in all passes
    dropped_runs: int  # of those, given up after too many faults: they will not come
    solved: int
    not_solved: int
    unread: int  # pass the tests and wait for a person: not solved, and not "not solved"
    unstable: int
    at_limit: int  # runs whose exit is a limit, however they ended up being judged
    solved_at_limit: dict[str, int]  # solved runs that had run into a limit, by which
    not_counted: int
    pass1: Interval | None
    pass1_if_accepted: Interval | None  # if every waiting result were accepted; None if none waits
    free: bool
    cost_per_resolved: Interval | None  # None for a free model, or with an unknown cost
    api_equivalent_per_resolved: float | None  # for a free model or an unreported cost
    wall_s: float | None  # median over usable runs
    no_usable_runs: list[str]
    unknown_cost: list[str]


class PairRow(_Model):
    """Two agents on the tasks both ran. All numbers of the difference are None, and no
    direction is given, unless the interval for it leaves zero out and the exact test agrees."""

    a: str  # the one ahead, if the two can be told apart; otherwise alphabetical
    b: str
    n_tasks: int
    unread_a: int
    unread_b: int
    distinguishable: bool
    point: float | None = None
    lo: float | None = None
    hi: float | None = None
    wins: int | None = None
    ties: int | None = None
    losses: int | None = None
    only_a: list[str]
    only_b: list[str]
    neither: list[str]


class Metric(_Model):
    """A process metric over one config's runs. A run where it was not measured counts neither
    way."""

    value: float | None  # a median or a share; None when no run measured it
    measured: int
    runs: int


class Agreement(_Model):
    agreeing: int
    double_graded: int
    unstable: int
    not_tested: int  # no change could be collected


class Dropped(_Model):
    id: str
    reason: str


class Excluded(_Model):
    campaigns: list[Dropped]
    configs: list[Dropped]
    tasks: list[Dropped]
    jobs: list[Dropped]
    given_back: list[Dropped]  # runs that the model's provider ended, and that were made again
    amendments: list[dict[str, str]]


class ReportData(_Model):
    campaigns: list[str]
    headline: bool  # False: none of the campaigns is a headline one
    made_up: bool
    manifests: dict[str, str | None]  # sha256 of each campaign's manifest
    labels: dict[str, Label]
    groups: dict[str, dict[str, Row]]  # "pooled" and each repo, then config id
    paired: list[PairRow]
    fresh: dict[str, dict[str, Row]]  # model id, then config id, on tasks newer than its data
    weak_tasks: list[str]  # tasks whose tests miss an obvious mistake
    without_weak: dict[str, Row]  # by config id; empty if there are none, or no others
    set_aside_tasks: list[str]  # tasks with tests that do not decide
    with_set_aside: dict[str, Row]  # a run must pass those tests too; empty without such tasks
    planned_passes: int  # the most runs of each task that any campaign plans
    with_dropped: dict[str, Row]  # the dropped tasks' graded runs counted; empty without any
    unknown_training: list[str]  # models whose end of training data is not known
    failure_modes: dict[str, dict[str, int]]
    process: dict[str, dict[str, Metric]]
    grader: Agreement
    excluded: Excluded
    spot_check: dict[str, str | None]


def rounded(value: float | None, digits: int) -> float | None:
    if value is None or not math.isfinite(value):
        return value
    # Sums of money land exactly halfway often enough, and there the last bit would decide.
    return round(value + 1e-9, digits) + 0.0  # never -0.0


def rounded_interval(interval: Interval, digits: int = 4) -> Interval:
    point, lo, hi = (rounded(v, digits) for v in (interval.point, interval.lo, interval.hi))
    assert point is not None and lo is not None and hi is not None
    return Interval(point=point, lo=lo, hi=hi)
