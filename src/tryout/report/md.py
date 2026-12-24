"""The report's Markdown pages, and the figures that sit in them.

Statements, diffs and everything an agent wrote are untrusted text: inline they are escaped so
that none of it renders, links or mentions anybody, and blocks are fenced beyond their own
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
from tryout.schema import Event

if TYPE_CHECKING:
    from tryout.report.build import Item, Source

# The ways an agent's own run can end, in the order of the chart; the last two are not its own.
FAILURE_MODES = (
    "resolved",
    "unread",
    "gate_fail",
    "timeout",
    "no_change",
    "build_break",
    "regression",
    "incomplete",
    "harness_error",
    "rate_limited",
)
_MODE_NAMES = {
    "resolved": "solved",
    "unread": "waiting for a person",
    "gate_fail": "gate fired",
    "no_change": "no change",
    "build_break": "does not build",
    "harness_error": "harness error (not counted)",
    "rate_limited": "rate limited (not counted)",
}
_VERDICTS = {
    "solved": "solved",
    "not_solved": "not solved",
    "unread": "passes, not yet read by a person",
}
MAX_EVENT_ROWS = 500
MAX_INPUT = 200
MAX_DIFF_LINES = 400
MAX_DIFF_BYTES = 1 << 20
MAX_LINE = 1000
MAX_NAMES = 200
_BANNER = f"> **{svg.MADE_UP}** These pages show what a report looks like, not a result.\n\n"


def esc(text: str) -> str:
    """One line of untrusted text that renders as itself."""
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


def pass_rate(row: Row) -> str:
    if row.pass1 is None:
        return "n/a"
    return f"{percent(row.pass1.point)}% [{percent(row.pass1.lo)}–{percent(row.pass1.hi)}]"


def cost(row: Row) -> str:
    api = row.api_equivalent_per_resolved
    also = "" if api is None else f"; API-equivalent {usd(api)}"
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
        return esc("; ".join(value)) or "none"
    return esc(str(value))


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
        "Agent",
        "Model",
        "CLI",
        "Effort",
        "Run dates",
        "Tasks",
        "Solved",
        "Not solved",
        "Waiting for a person",
        "Unstable",
        "pass@1 [95%]",
        "Cost per solved run [95%]",
        "Median time",
    ]
    body = []
    for config_id, row in rows.items():
        label = data.labels[config_id]
        body.append(
            [
                config_id,
                label.agent,
                esc(label.model_id),
                esc(label.cli_version),
                esc(label.effort or "default"),
                _dates(data, config_id),
                str(row.n_tasks),
                str(row.solved),
                str(row.not_solved),
                str(row.unread),
                str(row.unstable),
                pass_rate(row),
                cost(row),
                seconds(row.wall_s),
            ]
        )
    text = table(head, body)
    for config_id, row in rows.items():
        if row.no_usable_runs:
            text += f"\n{config_id} has no usable run on: {', '.join(row.no_usable_runs)}.\n"
        if row.unknown_cost:
            text += f"\n{config_id} has no known cost on: {', '.join(row.unknown_cost)}.\n"
    return text


def pair_sentence(pair: PairRow) -> str:
    if pair.point is None or pair.lo is None or pair.hi is None:
        return "no detectable difference"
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
    counted = [m for m in FAILURE_MODES if m not in ("harness_error", "rate_limited")]
    stacks = [(c, [modes[m] for m in counted]) for c, modes in data.failure_modes.items()]
    return {
        "figures/pass1.svg": svg.bars_with_intervals(
            "Tasks solved (pass@1, all repos weighted equally)", bars, data.made_up
        ),
        "figures/paired.svg": svg.forest(
            "Difference in share solved, task by task", pairs, data.made_up
        ),
        "figures/cost_vs_pass.svg": svg.scatter(
            "Share solved against cost", points, "Cost per solved run", left_out, data.made_up
        ),
        "figures/failure_modes.svg": svg.stacked_bars(
            "How runs ended",
            [_MODE_NAMES.get(m, m) for m in counted],
            stacks,
            data.made_up,
        ),
    }


def _footer(data: ReportData, command: str) -> str:
    if data.made_up:
        return (
            f"\n---\n\n{svg.MADE_UP} `tryout report` refuses synthetic runs, so only the "
            "report's own tests can build this.\n"
        )
    return f"\n---\n\nRegenerate with `{command}`\n"


def _index(source: Source, data: ReportData, out: Path, command: str, pages: list[str]) -> str:
    text = "# Results\n\n" + (_BANNER if data.made_up else "")
    if not data.headline:
        text += "None of these campaigns is a headline campaign.\n\n"
    text += (
        f"Campaigns: {', '.join(data.campaigns)}. Only a solved run counts as solved. A run "
        "that passes the tests and that a person has yet to read is shown on its own, in "
        "neither column beside it.\n\n"
        "Intervals are 95%. For pass@1 and differences they are Wilson score intervals with "
        "the number of tasks as the sample size; for cost, the wider of that and resampled "
        "tasks. A difference is stated only if its interval leaves zero out and an exact "
        "sign-flip test agrees. Configs are listed by name, not ranked.\n\n"
    )
    methodology = config.REPO_ROOT / "docs" / "methodology.md"
    if methodology.is_file():
        link = Path(methodology).resolve().relative_to(config.REPO_ROOT.resolve())
        up = "../" * len(out.resolve().relative_to(config.REPO_ROOT.resolve()).parts)
        text += f"[Methodology]({up}{link.as_posix()})\n\n"

    for group, rows in data.groups.items():
        title = "All repos, weighted equally" if group == "pooled" else group
        text += f"## {title}\n\n{leaderboard(data, rows)}\n"
    text += "![Share of tasks solved](figures/pass1.svg)\n\n"
    text += table(
        ["Config", "pass@1 [95%]"],
        [[c, pass_rate(r)] for c, r in data.groups["pooled"].items()],
    )
    text += "\n## Differences, task by task\n\n![Differences](figures/paired.svg)\n\n"
    text += _paired_table(data.paired) if data.paired else "Only one config: nothing to compare.\n"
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
        f"Agreeing: {g.agreeing} of {g.double_graded}. Unstable: {g.unstable}.\n"
    )
    for model, rows in data.fresh.items():
        text += (
            f"\n## Only tasks newer than the training data of {esc(model)}\n\n"
            f"{leaderboard(data, rows)}"
        )
    text += "\n## Excluded\n\nLeft out of the tables above.\n\n"
    out_rows = [
        [kind, item.id, esc(item.reason)]
        for kind, items in (
            ("campaign", data.excluded.campaigns),
            ("config", data.excluded.configs),
            ("task", data.excluded.tasks),
            ("dropped job", data.excluded.jobs),
        )
        for item in items
    ]
    out_rows += [
        ["amendment", esc(a.get("night", "")), esc(a.get("reason", ""))]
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
    text += "## Manifests\n\n" + table(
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
        [[k.replace("_", " "), esc("unknown" if v is None else str(v))] for k, v in labels.items()],
    )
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
                ["Test", "Why"], [[esc(s.test), esc(s.reason)] for s in v.set_aside]
            )
    return text + _footer(data, command)


def _timeline(folder: Path) -> str:
    path = folder / "trajectory.jsonl"
    if not path.is_file():
        return "No trajectory was kept.\n"
    rows: list[list[str]] = []
    more = False
    with open(path, "rb") as lines:
        for line in lines:
            if not line.strip():
                continue
            event = Event.model_validate_json(line)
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
                    esc(event.raw_tool or ""),
                    esc((event.input or "")[:MAX_INPUT]),
                    ended,
                ]
            )
    text = table(["t (s)", "Tool", "Raw tool", "Input", "Exit or error"], rows)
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
                esc(run.model_id_reported or cfg.model),
                esc(run.cli_version),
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
    if grading is None:
        facts.insert(0, ["outcome", "not graded"])
    else:
        facts = [
            ["outcome", _VERDICTS[grading.verdict]],
            ["failure mode", _MODE_NAMES.get(grading.failure_mode, grading.failure_mode)],
            ["fail-to-pass tests passed", f"{grading.f2p_passed} of {grading.f2p_total}"],
            ["kept tests failing", str(len(grading.p2p_failed))],
            ["unstable", "yes" if grading.unstable else "no"],
            ["gates", "; ".join(esc(f"{g.gate}: {g.evidence}") for g in grading.gates) or "none"],
            ["why a person should look", "; ".join(esc(r) for r in grading.review) or "-"],
            *facts,
        ]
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
    text = (_BANNER if data.made_up else "") + leaderboard(data, data.groups["pooled"])
    text += f"\n![Share of tasks solved]({where}/figures/pass1.svg)\n\n"
    text += f"[Full report]({where}/README.md)\n"
    return text + _footer(data, command)
