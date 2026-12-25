"""The report's Markdown pages, and the figures that sit in them.

Statements, diffs and everything an agent wrote are untrusted text: inline they are code spans,
in which GitHub renders, links and decorates nothing, and blocks are fenced beyond their own
backticks.
"""

# Ranges are written with an en dash.
# ruff: noqa: RUF001
from __future__ import annotations

import math
import re
from pathlib import Path
from typing import TYPE_CHECKING

from tryout import config, store
from tryout.report import svg
from tryout.report.data import Metric, PairRow, ReportData, Row, rounded
from tryout.schema import AgentConfig, Event, RunRecord
from tryout.stats.passk import Interval

if TYPE_CHECKING:
    from tryout.report.build import Item, Source

# The ways an agent's own run can end, in the order of the chart; the last three are not its own.
FAILURE_MODES = (
    "resolved",
    "unread",
    "gate_fail",
    "timeout",
    "no_change",
    "build_break",
    "regression",
    "incomplete",
    "refused",
    "tests_hung",
    "out_of_memory",
    "out_of_budget",
    "over_limit",
    "provider_failed",
    "request_rejected",
    "harness_error",
    "rate_limited",
    "given_back",
)
# The chart's parts, one colour each. The table beside it has every ending on its own line.
_CHART = (
    ("solved", ("resolved",)),
    ("waiting for a person", ("unread",)),
    ("passed, then turned down", ("refused",)),
    ("gate fired", ("gate_fail",)),
    ("stopped by a limit", ("timeout", "out_of_memory", "out_of_budget", "over_limit")),
    ("no change", ("no_change",)),
    ("fails the tests", ("tests_hung", "build_break", "regression", "incomplete")),
    ("stopped by the model's service", ("provider_failed", "request_rejected")),
)
_MODE_NAMES = {
    "resolved": "solved",
    "unread": "waiting for a person",
    "refused": "passed, then turned down",
    "out_of_memory": "out of memory",
    "out_of_budget": "out of budget",
    "over_limit": "over a size limit",
    "provider_failed": "the model's service failed",
    "request_rejected": "the model's service refused a request",
    "tests_hung": "tests never ended",
    "gate_fail": "gate fired",
    "no_change": "no change",
    "build_break": "does not build",
    "harness_error": "harness error (not counted)",
    "rate_limited": "rate limited (not counted)",
    "given_back": "run again (not counted)",
}
_VERDICTS = {
    "solved": "solved",
    "not_solved": "not solved",
    "unread": "passes, not yet read by a person",
}
_LIMIT_OF = {"oom": "out_of_memory"}  # a run's exit, as an ending is named
_NO_LABEL = {"hint": "none"}  # a reviewer found none; the others were not looked at
MAX_EVENT_ROWS = 500
MAX_INPUT = 200
MAX_DIFF_LINES = 400
MAX_DIFF_BYTES = 1 << 20
MAX_LINE = 1000
MAX_NAMES = 200
_PASS1 = "how often one run solves a task"
_BANNER = f"> **{svg.MADE_UP}** These pages show what a report looks like, not a result.\n\n"


def code(text: str) -> str:
    """One line of untrusted text. Escaping is not enough for it: GitHub makes links of addresses
    and pictures of ``:names:`` after it has undone the escapes, and a scan for secrets does not
    know a token with a backslash in it."""
    text = "".join(c if c.isprintable() else " " for c in text).strip()
    if not text:
        return ""
    ticks = "`" * (max((len(run) for run in re.findall(r"`+", text)), default=0) + 1)
    pad = " " if "`" in (text[0], text[-1]) else ""
    return f"{ticks}{pad}{text}{pad}{ticks}".replace("|", "\\|")


def esc(text: str) -> str:
    """One line of our own text, such as a reason or a label. For all else there is ``code``."""
    text = "".join(c if c.isprintable() else " " for c in text)
    text = re.sub(r"([\\`*_\[\]()#!|~{}])", r"\\\1", text)
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    # No mentions and no bare links; the entities' own "#" must not be escaped again.
    return text.replace("@", "&#64;").replace("://", "&#58;//").replace("www.", "www&#46;")


def fenced(text: str, language: str) -> str:
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{language}\n{text.rstrip(chr(10))}\n{fence}\n"


def table(head: list[str], rows: list[list[str]]) -> str:
    lines = [head, ["---"] * len(head), *rows]
    return "".join("| " + " | ".join(cells) + " |\n" for cells in lines)


def percent(share: float) -> str:
    return str(math.floor(share * 100 + 0.5))


def usd(value: float) -> str:
    return "∞" if math.isinf(value) else f"${value:.2f}"


def _rate(rate: Interval | None) -> str:
    if rate is None:
        return "n/a"
    return f"{percent(rate.point)}% [{percent(rate.lo)}–{percent(rate.hi)}]"


def pass_rate(row: Row) -> str:
    return _rate(row.pass1)


def model_of(run: RunRecord, cfg: AgentConfig) -> str:
    return run.model_id_reported or f"{cfg.model} (asked for, not reported)"


def cost(row: Row) -> str:
    api = row.api_equivalent_per_resolved
    also = "" if api is None else f"; API-equivalent {usd(api)}"
    if row.free and not row.solved:
        return "$0 (free model); nothing solved"
    if row.free:
        return "$0 (free model)" + (also or "; API-equivalent n/a")
    if row.cost_per_resolved is None:
        return "n/a" + also
    c = row.cost_per_resolved
    return f"{usd(c.point)} [{usd(c.lo)}–{usd(c.hi)}]"


def seconds(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.0f} s"


def _measure(metric: Metric) -> str:
    value = "not measured" if metric.value is None else f"{metric.value:g}"
    return f"{value} ({metric.measured} of {metric.runs})"


def _fact(value: object) -> str:
    """One process metric of one run."""
    if value is None:
        return "not measured"
    if isinstance(value, float):
        return str(rounded(value, 4))
    if isinstance(value, list):
        return code("; ".join(value)) or "none"
    return esc(str(value))


def _done(row: Row) -> str:
    dropped = f", {row.dropped_runs} dropped" if row.dropped_runs else ""
    return f"{row.runs} of {row.planned_runs} planned{dropped}"


def _dates(data: ReportData, config_id: str) -> str:
    label = data.labels[config_id]
    if label.first_run_date is None:
        return "not run"
    first, last = label.first_run_date.isoformat(), label.last_run_date
    assert last is not None
    return first if first == last.isoformat() else f"{first} to {last.isoformat()}"


def leaderboard(data: ReportData, rows: dict[str, Row]) -> str:
    head = [
        "Config",
        "pass@1 [95%]",
        "Tasks",
        "Runs",
        "Runs solved",
        "Runs not solved",
        "Runs waiting for a person",
        "Unstable runs",
        "Cost per solved run [95%]",
        "Median time",
        "Agent",
        "Model",
        "CLI",
        "Effort",
        "Run dates",
    ]
    body = []
    for config_id, row in rows.items():
        label = data.labels[config_id]
        body.append(
            [
                config_id,
                pass_rate(row),
                f"{row.n_tasks} of {row.n_tasks + len(row.no_usable_runs)}",
                _done(row),
                str(row.solved),
                str(row.not_solved),
                str(row.unread),
                str(row.unstable),
                cost(row),
                seconds(row.wall_s),
                label.agent,
                code(label.model_id),
                code(label.cli_version),
                esc(label.effort or "default"),
                _dates(data, config_id),
            ]
        )
    return table(head, body) + _notes(rows)


def _notes(rows: dict[str, Row], costs: bool = True) -> str:
    """What the numbers of a table leave unsaid, config by config."""
    lines = []
    for config_id, row in rows.items():
        if row.pass1_if_accepted is not None:
            lines.append(
                f"{config_id}, waiting for a person: {row.unread} of {row.runs} runs. A waiting "
                "run passed the tests and counts as not solved until somebody has read it. If all "
                f"were accepted, pass@1 would be {_rate(row.pass1_if_accepted)}."
            )
        if row.solved_at_limit:
            which = ", ".join(
                f"{_MODE_NAMES.get(_LIMIT_OF.get(limit, limit), limit)} {n}"
                for limit, n in row.solved_at_limit.items()
            )
            lines.append(
                f"{config_id}, solved although the run had hit a limit: "
                f"{sum(row.solved_at_limit.values())} of {row.solved} ({which})."
            )
        if row.no_usable_runs:
            lines.append(f"{config_id} has no usable run on: {', '.join(row.no_usable_runs)}.")
        if costs and row.unknown_cost:
            lines.append(f"{config_id} has no known cost on: {', '.join(row.unknown_cost)}.")
    return "".join(f"\n- {line}" for line in lines) + ("\n" if lines else "")


def _not_final(data: ReportData) -> str:
    """Can a number still change: does a run wait for a person, or is one still to come?"""
    rows = data.groups["pooled"].values()
    waiting = any(row.unread for row in (data.with_dropped or data.groups["pooled"]).values())
    to_come = any(row.runs + row.dropped_runs < row.planned_runs for row in rows)
    return " (not final)" if waiting or to_come else ""


def _headline(data: ReportData) -> str:
    """The first screen: the rate, what else it could be, and how much of the test is in."""
    rows = data.groups["pooled"]
    waiting = sum(row.unread for row in rows.values())
    runs = sum(row.runs for row in rows.values())
    planned = sum(row.planned_runs for row in rows.values())
    dropped = sum(row.dropped_runs for row in rows.values())
    said = []
    if waiting:
        verb = "run waits" if waiting == 1 else "runs wait"
        said.append(f"{waiting} {verb} for a person to read the change")
    left = sum(row.unread for row in data.with_dropped.values()) - waiting
    if data.with_dropped and left:
        verb = "run of a dropped task waits" if left == 1 else "runs of dropped tasks wait"
        said.append(f"{left} {verb} for a person")
    if runs < planned:
        times = f", as each task is to be run {data.planned_passes} times"
        said.append(
            f"{runs} of {planned} planned runs are in"
            + (f", {dropped} dropped" if dropped else "")
            + (times if data.planned_passes > 1 else "")
        )
    text = ""
    if said:
        start = "> **Not final.** " if _not_final(data) else "> "
        text += f"{start}{'; '.join(said)}.\n\n"
    text += _reading_aid(data)

    head = ["Config", "pass@1 [95%]"]
    if waiting:
        head.append("If waiting runs were accepted")
    if data.with_dropped:
        head.append("With the dropped tasks' runs")
    head += ["Runs done", "Agent", "Model", "CLI", "Run dates"]
    body = []
    for config_id, row in rows.items():
        label = data.labels[config_id]
        cells = [config_id, pass_rate(row)]
        if waiting:
            cells.append(_rate(row.pass1_if_accepted or row.pass1))
        if data.with_dropped:
            cells.append(pass_rate(data.with_dropped[config_id]))
        cells += [
            _done(row),
            label.agent,
            code(label.model_id),
            code(label.cli_version),
            _dates(data, config_id),
        ]
        body.append(cells)
    text += table(head, body) + _notes(rows, costs=False)
    if data.with_dropped:
        ran = [d for d in data.excluded.tasks if "runs left out" in d.reason]
        which = "; ".join(f"{d.id} ({esc(d.reason)})" for d in ran)
        text += (
            f"\nDropped from the test: {which}. The headline leaves such a task out; the column "
            "beside it counts its runs as they were graded.\n"
        )
        for config_id, row in data.with_dropped.items():
            if row.unread > rows[config_id].unread:
                wait = row.unread - rows[config_id].unread
                text += (
                    f"\n{config_id}: {wait} of these runs passed the tests and wait for a person. "
                    "If all were accepted, that column would be "
                    f"{_rate(row.pass1_if_accepted)}.\n"
                )
    if data.paired:
        text += (
            "\nRows are in name order, not ranked. What can be said between two is under "
            "differences, task by task, in the full report.\n"
        )
    return text


def _other_ways(data: ReportData) -> str:
    """The same runs counted otherwise, for the doubts a reader may have about the tasks."""
    ways: list[tuple[str, dict[str, Row], str]] = []
    if data.without_weak:
        ways.append(
            (
                "Without the tasks with weak tests",
                data.without_weak,
                f"Weak tests: those of {', '.join(data.weak_tasks)} miss an obvious mistake, so a "
                "run can pass there without being right.",
            )
        )
    if data.with_set_aside:
        ways.append(
            (
                "With the set-aside tests counted",
                data.with_set_aside,
                f"Set aside: some tests of {', '.join(data.set_aside_tasks)} ask for more than "
                "the issue tells, so they do not decide above. In this column a run must pass "
                "them too; where its test run could not tell, it has not.",
            )
        )
    if not ways:
        return ""
    head = ["Config", "pass@1 [95%]", *(title for title, _, _ in ways)]
    body = [
        [c, pass_rate(row), *(pass_rate(rows[c]) for _, rows, _ in ways)]
        for c, row in data.groups["pooled"].items()
    ]
    notes = "".join(f"\n{note}\n" for _, _, note in ways)
    return f"\n## Other ways to count\n\n{table(head, body)}{notes}"


def pair_sentence(pair: PairRow) -> str:
    if pair.point is None or pair.lo is None or pair.hi is None:
        return "too few tasks to tell"
    return (
        f"{pair.a} ahead of {pair.b} by {percent(pair.point)} points "
        f"[{percent(pair.lo)}–{percent(pair.hi)}]"
    )


def _paired_table(pairs: list[PairRow]) -> str:
    body = []
    for p in pairs:
        record = "–" if p.wins is None else f"{p.wins} / {p.ties} / {p.losses}"
        body.append(
            [
                f"{p.a} and {p.b}",
                str(p.n_tasks),
                pair_sentence(p),
                record,
                f"{p.unread_a} and {p.unread_b}",
            ]
        )
    head = ["Pair", "Tasks both ran", "Difference [95%]", "Won / tied / lost", "Waiting"]
    text = table(head, body)
    for p in pairs:
        for name, missing in ((p.a, p.only_b), (p.b, p.only_a), ("Either", p.neither)):
            if missing:
                who = f"{name} has" if name != "Either" else "Neither has"
                text += f"\n{who} no usable run on: {', '.join(missing)} ({p.a} and {p.b}).\n"
    return text


def figures(data: ReportData) -> dict[str, str]:
    rows = data.groups["pooled"]
    bars = [
        svg.Mark(
            c,
            row.pass1.point if row.pass1 else None,
            row.pass1.lo if row.pass1 else None,
            row.pass1.hi if row.pass1 else None,
            pass_rate(row),
        )
        for c, row in rows.items()
    ]
    pairs = [
        svg.Mark(f"{p.a} and {p.b}", p.point, p.lo, p.hi, pair_sentence(p)) for p in data.paired
    ]
    points, left_out = [], []
    for config_id, row in rows.items():
        spent = row.cost_per_resolved
        rate = row.pass1
        if rate is not None and row.free:
            x = lo = hi = 0.0
        elif rate is not None and spent is not None and math.isfinite(spent.point):
            x, lo, hi = spent.point, spent.lo, spent.hi
        else:
            left_out.append(f"{config_id} (cost {cost(row)})")
            continue
        note = f"{pass_rate(row)}, {cost(row)}"
        points.append(svg.Point(config_id, x, lo, hi, rate.point, rate.lo, rate.hi, note))
    stacks = [
        (c, [sum(modes[m] for m in modes_in) for _, modes_in in _CHART])
        for c, modes in data.failure_modes.items()
    ]
    made = {
        "figures/pass1.svg": svg.bars_with_intervals(
            f"pass@1: {_PASS1}{_not_final(data)}", bars, data.made_up
        ),
        "figures/failure_modes.svg": svg.stacked_bars(
            "How runs ended",
            [name for name, _ in _CHART],
            stacks,
            data.made_up,
        ),
    }
    if pairs:
        made["figures/paired.svg"] = svg.forest(
            "Difference in share solved, task by task", pairs, data.made_up
        )
    if _costs(data):
        made["figures/cost_vs_pass.svg"] = svg.scatter(
            "Share solved against cost", points, "Cost per solved run", left_out, data.made_up
        )
    return made


def _costs(data: ReportData) -> bool:
    """Is there a cost to set against another?"""
    rows = data.groups["pooled"].values()
    return len(rows) > 1 and any(not row.free for row in rows)


def _footer(data: ReportData, command: str) -> str:
    if data.made_up:
        return (
            f"\n---\n\n{svg.MADE_UP} `tryout report` refuses synthetic runs, so only the "
            "report's own tests can build this.\n"
        )
    return f"\n---\n\nRegenerate with `{command}`\n"


def _reading_aid(data: ReportData) -> str:
    """What the main number means, and what it does not cover, for whoever sees only the table."""
    repos = [name for name in data.groups if name != "pooled"]
    where = f"all from {repos[0]}" if len(repos) == 1 else "with every repository weighing the same"
    tasks = max(
        (row.n_tasks + len(row.no_usable_runs) for row in data.groups["pooled"].values()),
        default=0,
    )
    trial = "" if data.headline else "**Trial runs, not a result to quote.**\n\n"
    over = "1 task" if tasks == 1 else f"{tasks} tasks"
    have = sorted({row.n_tasks for row in data.groups["pooled"].values()})
    if have and have[0] < tasks:
        some = str(have[0]) if len(have) == 1 else f"{have[0]} to {have[-1]}"
        over = f"the {some} of {tasks} tasks that have a run to count"
    return (
        f"{trial}pass@1 is {_PASS1}: each task's share of solved runs, averaged over {over}, "
        f"{where}. In brackets is the 95% interval: with this few tasks, the rate on others like "
        "them could be anywhere in it.\n\n"
    )


def _repeat(source: Source) -> str:
    """What the runs were made with, as their own records and the campaign say it."""
    text = "\n## To repeat the test\n"
    for campaign in source.campaigns:
        runs = [i.run for i in source.items if i.run.campaign == campaign.id]
        rows = [
            ["planned runs of each task", str(campaign.samples)],
            ["time limit of a run", f"{campaign.agent_timeout_s} s"],
            ["time limit of the tests", f"{campaign.grade_timeout_s} s"],
            ["sha256 of the frozen tasks", code(campaign.frozen_hash)],
            ["version of this tool", code(", ".join(sorted({r.tool_sha for r in runs})))],
            ["images", code(", ".join(sorted({r.image_digest for r in runs})))],
        ]
        for cfg in campaign.configs:
            own = [r for r in runs if r.config_id == cfg.id]
            clis = {f"{r.cli_version} sha256 {r.cli_sha256}" for r in own}
            limits = cfg.limits
            budget = limits and f"{limits.budget_input} and {limits.budget_output}"
            sizes = limits and f"{limits.context} and {limits.output}"
            rows += [
                [f"{cfg.id}: CLI", code(", ".join(sorted(clis))) or "not run"],
                [f"{cfg.id}: model asked for", code(cfg.model)],
                [f"{cfg.id}: hosted by", code(cfg.endpoint or "") or "not recorded"],
                [f"{cfg.id}: token budget, in and out", budget or "not recorded"],
                [f"{cfg.id}: context and output limit", sizes or "not recorded"],
                [f"{cfg.id}: extra arguments", code(" ".join(cfg.extra_args)) or "none"],
                [f"{cfg.id}: most turns", str(cfg.max_turns or "not set")],
                [
                    f"{cfg.id}: most spent",
                    "not set" if cfg.max_budget_usd is None else usd(cfg.max_budget_usd),
                ],
            ]
        text += f"\n{campaign.id}:\n\n{table(['What', 'Value'], rows)}\n"
        text += (
            f"The runs themselves are in the Release asset `runs-{campaign.id}.tar.gz`. The page "
            "of a task has its base commit, the page of a run its image and tokens.\n"
        )
    return text


def _index(source: Source, data: ReportData, out: Path, command: str, pages: list[str]) -> str:
    text = "# Results\n\n" + (_BANNER if data.made_up else "")
    text += _headline(data)
    text += f"\nCampaigns: {', '.join(data.campaigns)}.\n\n"
    text += (
        "Intervals are 95%. For pass@1 and differences they are Wilson score intervals with "
        "the number of tasks as the sample size; for cost, the wider of that and resampled "
        "tasks. They say what other tasks like these could give, not tasks of another kind.\n\n"
    )
    if data.paired:
        text += (
            "A difference is stated only if its interval leaves zero out and an exact sign-flip "
            "test agrees. Configs are listed by name, not ranked.\n\n"
        )
    methodology = config.REPO_ROOT / "docs" / "methodology.md"
    if methodology.is_file():
        link = Path(methodology).resolve().relative_to(config.REPO_ROOT.resolve())
        up = "../" * len(out.resolve().relative_to(config.REPO_ROOT.resolve()).parts)
        text += f"[Methodology]({up}{link.as_posix()})\n\n"

    for group, rows in data.groups.items():
        if group == "pooled" and len(data.groups) == 2:
            continue  # one repo: the same table twice
        title = "All repos, weighted equally" if group == "pooled" else group
        text += f"## {title}\n\n{leaderboard(data, rows)}\n"
    text += f"![pass@1: {_PASS1}](figures/pass1.svg)\n\n"
    text += table(
        ["Config", "pass@1 [95%]"],
        [[c, pass_rate(r)] for c, r in data.groups["pooled"].items()],
    )
    text += _other_ways(data)
    if data.paired:
        text += "\n## Differences, task by task\n\n![Differences](figures/paired.svg)\n\n"
        text += _paired_table(data.paired)
    if _costs(data):
        text += "\n## Cost\n\n![Share solved against cost](figures/cost_vs_pass.svg)\n\n"
        text += table(
            ["Config", "pass@1 [95%]", "Cost per solved run [95%]"],
            [[c, pass_rate(r), cost(r)] for c, r in data.groups["pooled"].items()],
        )
    text += "\n## How runs ended\n\n![How runs ended](figures/failure_modes.svg)\n\n"
    text += table(
        ["Ending", *data.failure_modes],
        [
            [_MODE_NAMES.get(m, m), *(str(v[m]) for v in data.failure_modes.values())]
            for m in FAILURE_MODES
        ]
        + [
            [
                "of all these: had hit a limit",
                *(str(row.at_limit) for row in data.groups["pooled"].values()),
            ]
        ],
    )
    names = next(iter(data.process.values()), {})
    text += (
        "\n## Process\n\nMedians over runs; a `share` is the part of the runs. Each is taken "
        "over the runs that measured it, shown in brackets out of all runs.\n\n"
    )
    text += table(
        ["Measure", *data.process],
        [
            [
                name.replace("_", " "),
                *(_measure(v[name]) for v in data.process.values()),
            ]
            for name in names
        ],
    )
    g = data.grader
    text += (
        "\n## Grader\n\nEvery result is tested twice, and a third time if the two disagree. "
        f"Agreeing: {g.agreeing} of {g.double_graded}. Unstable: {g.unstable}."
        + (f" Not tested, as no change could be collected: {g.not_tested}." if g.not_tested else "")
        + "\n"
    )
    for model, rows in data.fresh.items():
        newer, among = (
            max(row.n_tasks + len(row.no_usable_runs) for row in some.values())
            for some in (rows, data.groups["pooled"])
        )
        text += f"\n## Only tasks newer than the training data of {code(model)}\n\n"
        if newer < among:
            text += (
                f"The fixes of the other {among - newer} of {among} tasks may have been public "
                "before its training data ended, so it may have seen them.\n\n"
            )
        text += leaderboard(data, rows) if newer else "No task is newer.\n"
    if data.unknown_training:
        text += (
            "\n## Training data\n\nThe end of the training data is not known here for "
            f"{', '.join(map(code, data.unknown_training))}, so the fixes of these tasks may have "
            "been seen in training.\n"
        )
    text += "\n## Excluded\n\nLeft out of the tables above.\n\n"
    out_rows = [
        [kind, item.id, code(item.reason) if kind == "dropped job" else esc(item.reason)]
        for kind, items in (
            ("campaign", data.excluded.campaigns),
            ("config", data.excluded.configs),
            ("task", data.excluded.tasks),
            ("dropped job", data.excluded.jobs),
            ("run made again", data.excluded.given_back),
        )
        for item in items
    ]
    out_rows += [
        ["amendment", esc(a.get("day", "")), esc(a.get("reason", ""))]
        for a in data.excluded.amendments
    ]
    text += table(["Kind", "Which", "Why"], out_rows) if out_rows else "Nothing.\n"
    text += "\n## Spot-check\n\n"
    for campaign, summary in data.spot_check.items():
        said = (
            "no spot-check recorded."
            if summary is None
            else " ".join(esc(line) for line in summary.splitlines() if line)
        )
        text += f"{campaign}: {said}\n\n"
    text = text.rstrip("\n") + "\n" + _repeat(source)
    text += "\n## Manifests\n\n" + table(
        ["Campaign", "sha256"], [[c, sha or "none"] for c, sha in data.manifests.items()]
    )
    links = ", ".join(f"[{p}](tasks/{p}.md)" for p in pages)
    text += f"\n## Tasks\n\n{links}\n"
    return text + _footer(data, command)


def _task_page(source: Source, data: ReportData, task_id: str, command: str) -> str:
    task = source.tasks[task_id]
    _, gold, _ = store.read_task(task_id)
    text = f"# {task_id}\n\n" + (_BANNER if data.made_up else "")
    text += f"[Pull request {task.pr}](https://github.com/{task.repo}/pull/{task.pr})\n\n"
    labels = task.labels.model_dump()
    text += table(
        ["Label", "Value"],
        [
            [k.replace("_", " "), esc(str(v)) if v is not None else _NO_LABEL.get(k, "unknown")]
            for k, v in labels.items()
        ],
    )
    text += f"\nThe agent starts from commit `{task.base_sha}`.\n"
    text += "\n## Results\n\n"
    body = []
    for item in source.items:
        run = item.run
        if run.task_id != task_id:
            continue
        said = (
            f"not graded ({run.exit})"
            if item.grading is None
            else _VERDICTS[item.grading.verdict] + (", unstable" if item.grading.unstable else "")
        )
        link = f"[{said}](../runs/{run.campaign}/{run.run_id}.md)"
        body.append([run.config_id, run.campaign, str(run.sample), str(run.attempt), link])
    body.sort(key=lambda r: (r[0], r[1], int(r[2]), int(r[3])))
    text += table(["Config", "Campaign", "Sample", "Attempt", "Outcome"], body)
    text += f"\n## Statement\n\n{fenced(task.statement, 'text')}"
    text += f"\n## The merged fix\n\n{fenced(gold, 'diff')}"
    if (store.task_dir(task_id) / "validation.json").is_file():
        v = store.read_validation(task_id)
        for title, tests in (("Fail before the fix, pass after", v.f2p), ("Keep passing", v.p2p)):
            listed = "\n".join(tests[:MAX_NAMES]) or "none"
            text += f"\n## {title} ({len(tests)})\n\n{fenced(listed, 'text')}"
            if len(tests) > MAX_NAMES:
                text += f"\nThe first {MAX_NAMES} are listed.\n"
        if v.set_aside:
            text += "\n## Set aside: these do not decide\n\n" + table(
                ["Test", "Why"], [[code(s.test), esc(s.reason)] for s in v.set_aside]
            )
    return text + _footer(data, command)


def _timeline(folder: Path) -> str:
    path = folder / "trajectory.jsonl"
    if not path.is_file():
        return "No trajectory was kept.\n"
    rows: list[list[str]] = []
    more = unfinished = cut = False
    with open(path, "rb") as lines:
        for line in lines:
            if not line.strip():
                continue
            event = Event.model_validate_json(line)
            unfinished = unfinished or event.kind == "log_incomplete"
            cut = cut or event.kind == "log_cut"
            if event.kind not in ("tool_call", "tool_result", "error"):
                continue
            if len(rows) == MAX_EVENT_ROWS:
                more = True
                break
            ended = "" if event.exit_code is None else f"exit {event.exit_code}"
            if event.is_error:
                ended = f"error {ended}".strip()
            rows.append(
                [
                    f"{rounded(event.t, 4):.1f}",
                    event.tool or event.kind,
                    code(event.raw_tool or ""),
                    code((event.input or "")[:MAX_INPUT]),
                    ended,
                ]
            )
    text = table(["t (s)", "Tool", "Raw tool", "Input", "Exit or error"], rows)
    if unfinished:
        text += "\nThe agent's log was not read to its end, so this list may be incomplete.\n"
    if cut:
        text += (
            "\nThe agent was stopped in the middle of a line of its log, so its last step may be "
            "missing here.\n"
        )
    return text + (f"\nOnly the first {MAX_EVENT_ROWS} rows are shown.\n" if more else "")


def _diff(item: Item) -> str:
    path = item.folder / "agent.diff"
    if not path.is_file():
        return "No diff was kept.\n"
    with open(path, "rb") as handle:
        data = handle.read(MAX_DIFF_BYTES + 1)
    if not data.strip():
        return "The agent changed nothing.\n"
    lines = data[:MAX_DIFF_BYTES].decode("utf-8", "replace").split("\n")
    if lines[-1] == "":
        lines.pop()
    cut = len(data) > MAX_DIFF_BYTES or len(lines) > MAX_DIFF_LINES
    cut = cut or any(len(line) > MAX_LINE for line in lines[:MAX_DIFF_LINES])
    text = fenced("\n".join(line[:MAX_LINE] for line in lines[:MAX_DIFF_LINES]), "diff")
    if cut:
        run = item.run
        text += (
            f"\nCut. The whole diff is `runs/{run.campaign}/{run.run_id}/agent.diff` in the "
            f"Release asset `runs-{run.campaign}.tar.gz`.\n"
        )
    return text


def _run_page(source: Source, data: ReportData, item: Item, command: str) -> str:
    run, grading = item.run, item.grading
    cfg = source.configs[run.config_id]
    text = f"# {run.run_id}\n\n" + (_BANNER if data.made_up else "")
    text += table(
        ["Agent", "Model", "CLI", "Effort", "Date", "Task"],
        [
            [
                cfg.agent,
                code(model_of(run, cfg)),
                code(run.cli_version),
                esc(cfg.effort or "default"),
                run.started_at.date().isoformat(),
                f"[{run.task_id}](../../tasks/{run.task_id}.md)"
                if run.task_id in source.tasks
                else run.task_id,
            ]
        ],
    )
    spent = run.usage.cost_usd
    facts = [["exit", run.exit], ["time", seconds(rounded(run.wall_s, 1))]]
    facts.append(["cost reported", "n/a" if spent is None else usd(rounded(spent, 4) or 0.0)])
    facts += [
        [
            f"{name.removesuffix('_tokens').replace('_', ' ')} tokens",
            _fact(getattr(run.usage, name)),
        ]
        for name in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
    ]
    facts += [["image", code(run.image_digest)], ["version of this tool", code(run.tool_sha)]]
    if run.log_cut:
        facts.append(["agent log's last line", "cut off when we stopped the agent"])
    if grading is None:
        facts.insert(0, ["outcome", "not graded"])
        if why := run.given_back or run.harness_reason:
            facts.insert(1, ["not counted, because", esc(why)])
    else:
        failed = grading.p2p_failed
        facts = [
            ["outcome", _VERDICTS[grading.verdict]],
            ["failure mode", _MODE_NAMES.get(grading.failure_mode, grading.failure_mode)],
            [
                "fail-to-pass tests passed",
                "not tested" if failed is None else f"{grading.f2p_passed} of {grading.f2p_total}",
            ],
            ["kept tests failing", "not tested" if failed is None else str(len(failed))],
            ["unstable", "not tested" if failed is None else "yes" if grading.unstable else "no"],
            ["gates", "; ".join(code(f"{g.gate}: {g.evidence}") for g in grading.gates) or "none"],
            ["why a person should look", "; ".join(code(r) for r in grading.review) or "-"],
            *facts,
        ]
        if run.harness_reason is not None:  # the run counts, but its change could not be tested
            facts.insert(2, ["ended so, because", esc(run.harness_reason)])
        if grading.refused_because is not None:
            facts.append(["turned down because", code(grading.refused_because)])
        aside = grading.set_aside_failed
        said_aside = "could not tell" if aside is None else "; ".join(map(code, aside)) or "none"
        if failed is None:
            said_aside = "not tested"
        # A grading without the mark is from before there was one.
        if not getattr(grading, "log_complete", True):
            facts.append(["agent log read to its end", "no"])
        facts.append(["set-aside tests failing", said_aside])
        if grading.reading is not None:
            said = f"{grading.reading.by}, {grading.reading.on}: {grading.reading.reason}"
            facts.append(["read by", esc(said)])
    text += "\n## Outcome\n\n" + table(["What", "Value"], facts)
    if grading is not None:
        process = grading.process.model_dump()
        text += "\n## Process\n\n" + table(
            ["Measure", "Value"], [[k.replace("_", " "), _fact(v)] for k, v in process.items()]
        )
    text += f"\n## Timeline\n\n{_timeline(item.folder)}"
    text += f"\n## Final diff\n\n{_diff(item)}"
    return text + _footer(data, command)


def pages(source: Source, data: ReportData, out: Path, command: str) -> dict[str, bytes]:
    tasks = sorted(source.tasks)
    text = {"README.md": _index(source, data, out, command, tasks), **figures(data)}
    for task_id in tasks:
        text[f"tasks/{task_id}.md"] = _task_page(source, data, task_id, command)
    for item in source.items:
        name = f"runs/{item.run.campaign}/{item.run.run_id}.md"
        text[name] = _run_page(source, data, item, command)
    return {name: page.encode("utf-8", "replace") for name, page in text.items()}


def readme_block(data: ReportData, where: str, command: str) -> str:
    text = (_BANNER if data.made_up else "") + _headline(data)
    text += f"\n![pass@1: {_PASS1}]({where}/figures/pass1.svg)\n\n"
    text += f"[Full report]({where}/README.md)\n"
    return text + _footer(data, command)
