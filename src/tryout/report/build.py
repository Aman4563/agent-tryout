"""Read campaigns, tasks and graded runs, and turn them into the report."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shlex
from collections import Counter
from dataclasses import dataclass
from itertools import combinations
from pathlib import Path
from statistics import median

import yaml

from tryout import config, store
from tryout.agents.base import load_decisions
from tryout.grade.failure import not_graded
from tryout.mine.freshness import freshness, load_cutoffs
from tryout.queue.governor import TASK_DROPPED
from tryout.report import md
from tryout.report.data import (
    Agreement,
    Dropped,
    Excluded,
    Label,
    Metric,
    PairRow,
    Price,
    ReportData,
    ReportError,
    Row,
    rounded,
    rounded_interval,
)
from tryout.schema import (
    AgentConfig,
    Campaign,
    Grading,
    Manifest,
    ProcessMetrics,
    RunRecord,
    TaskSpec,
    Usage,
)
from tryout.stats.bootstrap import cost_interval, paired
from tryout.stats.passk import TaskScore, by_repo, cost_per_resolved
from tryout.stats.tally import GradedRun, tally, task_score
from tryout.stats.wilson import rate_interval

__all__ = ["ReportError", "api_equivalent_usd", "build_report", "render_report"]

START, END = "<!-- tryout:results:start -->", "<!-- tryout:results:end -->"
# Ids become file names and link targets.
_SAFE_ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*")
_PLAIN_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ()_-]*")  # no dot, slash or colon
_MODE_OF = {"solved": "resolved", "unread": "unread"}  # no other failure mode goes with these


def api_equivalent_usd(usage: Usage, model_id: str, prices: list[Price]) -> float | None:
    """What these tokens cost at the public list price; None without a price or a count."""
    matching = [p for p in prices if model_id.startswith(p.match)]
    counts = (
        usage.input_tokens,
        usage.output_tokens,
        usage.cache_read_tokens,
        usage.cache_write_tokens,
    )
    if not matching or None in counts:
        return None
    price = max(matching, key=lambda p: len(p.match))
    rates = (
        price.input_per_m,
        price.output_per_m,
        price.cache_read_per_m,
        price.cache_write_per_m,
    )
    return math.fsum(n * rate for n, rate in zip(counts, rates, strict=True) if n) / 1_000_000


@dataclass(frozen=True)
class Item:
    """One run, where it is, and whether the headline tables count it."""

    run: RunRecord
    grading: Grading | None
    folder: Path

    @property
    def graded(self) -> GradedRun:
        return GradedRun(self.run, self.grading)


@dataclass(frozen=True)
class Source:
    campaigns: list[Campaign]
    items: list[Item]
    tasks: dict[str, TaskSpec]
    configs: dict[str, AgentConfig]
    prices: list[Price]


def _safe(name: str) -> str:
    if not _SAFE_ID.fullmatch(name):
        raise ReportError(f"{name!r} cannot be used as a file name")
    return name


def _yaml_list(path: Path) -> list[object]:
    if not path.is_file():
        return []
    return list(yaml.safe_load(path.read_text(encoding="utf-8")) or [])


def _jsonl(path: Path) -> list[dict[str, str]]:
    if not path.is_file():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def _manifest(campaign: str) -> tuple[str | None, list[dict[str, str]]]:
    path = config.REPO_ROOT / "campaigns" / campaign / "manifest.json"
    if not path.is_file():
        return None, []
    data = path.read_bytes()
    return hashlib.sha256(data).hexdigest(), Manifest.model_validate_json(data).amendments


def _items(campaign: Campaign, runs_root: Path) -> list[Item]:
    found: list[Item] = []
    for path in sorted((runs_root / campaign.id).glob("*/run.json")):
        run = RunRecord.model_validate_json(path.read_bytes())
        _safe(run.run_id)
        if run.campaign != campaign.id or run.run_id != path.parent.name:
            raise ReportError(f"{path.parent.name}: run.json names another run")
        if run.task_id not in campaign.task_ids:
            raise ReportError(f"{run.run_id}: its task is not in campaign {campaign.id}")
        if run.config_id not in {c.id for c in campaign.configs}:
            raise ReportError(f"{run.run_id}: its config is not in campaign {campaign.id}")
        graded = path.parent / "grading.json"
        grading = Grading.model_validate_json(graded.read_bytes()) if graded.is_file() else None
        if grading is not None:
            mode = grading.failure_mode if grading.failure_mode in _MODE_OF.values() else None
            if _MODE_OF.get(grading.verdict) != mode:
                raise ReportError(f"{run.run_id}: its verdict and its failure mode disagree")
        found.append(Item(run, grading, path.parent))
    return found


def _made_up(items: list[Item], configs: dict[str, AgentConfig]) -> bool:
    """Is any run not a real agent's? The scripted agent's never is, whatever its record says."""
    return any(i.run.synthetic or configs[i.run.config_id].agent == "fake" for i in items)


def _load(campaign_ids: list[str], runs_root: Path, allow_synthetic: bool) -> Source:
    if not campaign_ids:
        raise ReportError("no campaign to report")
    campaigns = [store.load_campaign(_safe(i)) for i in sorted(set(campaign_ids))]
    items = [item for campaign in campaigns for item in _items(campaign, runs_root)]
    if not items:
        raise ReportError("no runs to report")
    configs: dict[str, AgentConfig] = {}
    for campaign in campaigns:
        for cfg in campaign.configs:
            if configs.setdefault(_safe(cfg.id), cfg) != cfg:
                raise ReportError(f"config {cfg.id} differs between campaigns")
    for campaign in campaigns:
        for cfg in campaign.configs:
            # The value is not repeated: an address can hold an account.
            if cfg.endpoint is not None and not _PLAIN_NAME.fullmatch(cfg.endpoint):
                raise ReportError(f"{cfg.id} in {campaign.id}: the endpoint must be a plain name")
            unrecorded = cfg.limits is None or cfg.endpoint is None
            if campaign.headline and cfg.agent != "fake" and unrecorded:
                raise ReportError(
                    f"{cfg.id} in {campaign.id}: a headline campaign needs the token limits and "
                    "endpoint of a hosted model"
                )
    if not allow_synthetic and _made_up(items, configs):
        raise ReportError("synthetic runs cannot be reported")
    tasks: dict[str, TaskSpec] = {}
    for task_id in sorted({t for c in campaigns for t in c.task_ids}):
        if (store.task_dir(_safe(task_id)) / "task.json").is_file():
            tasks[task_id] = store.read_task(task_id)[0]
    raw = _yaml_list(config.REPO_ROOT / "data" / "prices.yaml")
    return Source(campaigns, items, tasks, configs, [Price.model_validate(p) for p in raw])


def _dropped_tasks(task_ids: set[str]) -> dict[str, str]:
    dropped = {
        d["task_id"]: d["reason"] for d in _jsonl(config.REPO_ROOT / "tasks" / "drops.jsonl")
    }
    for task_id in task_ids:
        if (store.task_dir(task_id) / "validation.json").is_file():
            v = store.read_validation(task_id)
            if v.status == "dropped":
                dropped.setdefault(task_id, v.drop_detail or v.drop_reason or "dropped")
    return {t: reason for t, reason in sorted(dropped.items()) if t in task_ids}


def _hit_a_limit(run: RunRecord) -> bool:
    return run.timed_out or run.exit in ("timeout", "oom", "out_of_budget", "over_limit")


def _slug(source: Source, task_id: str) -> str:
    spec = source.tasks.get(task_id)
    return spec.slug if spec else task_id.rpartition("-")[0]


def _must_pass_set_aside(item: Item, tasks: set[str]) -> Item:
    """The run as it would count if the set-aside tests decided too. Where the test run could not
    tell how they ended, it has not passed them."""
    grading = item.grading
    if (
        grading is None
        or item.run.task_id not in tasks
        or grading.set_aside_failed == []
        or grading.verdict == "not_solved"
    ):
        return item
    update = {"verdict": "not_solved", "failure_mode": "incomplete"}
    return Item(item.run, grading.model_copy(update=update), item.folder)


def _countable(item: Item) -> bool:
    """Has this run a grading, or is it one that never gets one?"""
    return item.grading is not None or not_graded(item.run) is not None


def _counts(item: Item) -> bool:
    """Is it one of the agent's own runs, which the tables count?"""
    return tally([item.graded]).runs == 1


def _row(
    source: Source, counted: list[Campaign], config_id: str, items: list[Item], tasks: list[str]
) -> tuple[Row, dict[str, TaskScore]]:
    """One config's row over ``tasks``, and its scores on those it has a usable run for."""
    planned = sum(
        c.samples * len(set(tasks) & set(c.task_ids))
        for c in counted
        if any(cfg.id == config_id for cfg in c.configs)
    )
    dropped = {
        d["job_id"]
        for c in counted
        for d in _jsonl(config.REPO_ROOT / "campaigns" / c.id / "drops.jsonl")
        if d["config_id"] == config_id and d["task_id"] in tasks
    }
    by_task = {t: [i for i in items if i.run.task_id == t] for t in tasks}
    every = {t: task_score(t, _slug(source, t), [i.graded for i in by_task[t]]) for t in tasks}
    scores = {t: s for t, s in every.items() if s.n}
    counts = tally([i.graded for t in tasks for i in by_task[t]])
    usable = [i for t in scores for i in by_task[t] if tally([i.graded]).runs]
    free = bool(usable) and all(i.run.usage.cost_source == "free" for i in usable)
    unknown = sorted(t for t, s in scores.items() if s.cost_usd is None)

    cost = None
    if scores and not free and not unknown:
        cost = rounded_interval(cost_interval(list(scores.values())))
    api = None
    if scores and (free or unknown):
        priced: list[TaskScore] = []
        for task_id, score in scores.items():
            values = [
                api_equivalent_usd(
                    i.run.usage,
                    i.run.model_id_reported or source.configs[i.run.config_id].model,
                    source.prices,
                )
                for i in by_task[task_id]
                if i in usable
            ]
            if None in values:
                break
            total = math.fsum(v for v in values if v is not None)
            priced.append(score.model_copy(update={"cost_usd": total}))
        else:
            repos = by_repo(priced)
            api = rounded(math.fsum(cost_per_resolved(r) for r in repos) / len(repos), 4)

    limits = [
        "timeout" if i.run.timed_out else i.run.exit
        for i in usable
        if i.grading is not None and i.grading.verdict == "solved" and _hit_a_limit(i.run)
    ]
    accepted = [s.model_copy(update={"c": s.c + s.unread, "unread": 0}) for s in scores.values()]
    row = Row(
        n_tasks=len(scores),
        runs=counts.runs,
        planned_runs=planned,
        dropped_runs=len(dropped),
        solved=counts.solved,
        not_solved=counts.not_solved,
        unread=counts.unread,
        unstable=counts.unstable,
        at_limit=sum(_hit_a_limit(i.run) for i in usable),
        solved_at_limit=dict(sorted(Counter(limits).items())),
        not_counted=counts.not_counted,
        pass1=rounded_interval(rate_interval(list(scores.values()))) if scores else None,
        pass1_if_accepted=rounded_interval(rate_interval(accepted)) if counts.unread else None,
        free=free,
        cost_per_resolved=cost,
        api_equivalent_per_resolved=api,
        wall_s=rounded(median(i.run.wall_s for i in usable), 1) if usable else None,
        no_usable_runs=sorted(set(tasks) - set(scores)),
        unknown_cost=unknown,
    )
    return row, scores


def _pair(a: str, b: str, scores: dict[str, dict[str, TaskScore]], rows: dict[str, Row]) -> PairRow:
    both = sorted(scores[a].keys() & scores[b].keys())
    unread_a = sum(scores[a][t].unread for t in both)
    unread_b = sum(scores[b][t].unread for t in both)
    base = PairRow(
        a=a,
        b=b,
        n_tasks=len(both),
        unread_a=unread_a,
        unread_b=unread_b,
        distinguishable=False,
        only_a=sorted(scores[a].keys() - scores[b].keys()),
        only_b=sorted(scores[b].keys() - scores[a].keys()),
        neither=sorted(set(rows[a].no_usable_runs) & set(rows[b].no_usable_runs)),
    )
    if not both:
        return base
    found = paired(scores[a], scores[b])
    # The interval that the report prints is the wide one, so it too has to leave zero out.
    wide = rounded_interval(found.wide)
    if not (found.distinguishable and (wide.lo > 0 or wide.hi < 0)):
        return base
    shown = {
        "distinguishable": True,
        "point": wide.point,
        "lo": wide.lo,
        "hi": wide.hi,
        "wins": found.wins,
        "ties": found.ties,
        "losses": found.losses,
    }
    if wide.point > 0:
        return base.model_copy(update=shown)
    return base.model_copy(
        update=shown
        | {
            "a": b,
            "b": a,
            "unread_a": unread_b,
            "unread_b": unread_a,
            "point": -wide.point,
            "lo": -wide.hi,
            "hi": -wide.lo,
            "wins": found.losses,
            "losses": found.wins,
            "only_a": base.only_b,
            "only_b": base.only_a,
        }
    )


def _set_aside(item: Item) -> bool:
    """Is it a run that got no grade, as its task was dropped?"""
    return (item.run.harness_reason or "").startswith(f"{TASK_DROPPED}: ")


def _with_runs(reason: str, items: list[Item]) -> str:
    """Why something is left out, with what the reader does not get to see because of it."""
    if not items:
        return reason
    counts = tally([i.graded for i in items if _countable(i)])
    text = f"{reason}; runs left out: {len(items)}"
    # Only what has a grade is solved or not. Of the others "solved: 0" would read like failures.
    if any(i.grading is not None for i in items):
        text += f", solved: {counts.solved}"
    text += f", waiting for a person: {counts.unread}" if counts.unread else ""
    aside = sum(map(_set_aside, items))
    text += f", set aside, as its task was dropped: {aside}" if aside else ""
    lost = sum(not_graded(i.run) is not None and not _set_aside(i) for i in items)
    text += f", not counted, as they say nothing about the agent: {lost}" if lost else ""
    ungraded = sum(not _countable(i) for i in items)
    return text + (f", never graded: {ungraded}" if ungraded else "")


def _label(cfg: AgentConfig, items: list[Item]) -> Label:
    runs = [i.run for i in items]
    asked = [i.run for i in items if _counts(i)] or runs
    days = sorted(r.started_at.date() for r in runs)
    return Label(
        agent=cfg.agent,
        cli_version=", ".join(sorted({r.cli_version for r in runs})) or "not run",
        model_id=", ".join(sorted({md.model_of(r, cfg) for r in asked})) or cfg.model,
        effort=cfg.effort,
        first_run_date=days[0] if days else None,
        last_run_date=days[-1] if days else None,
    )


def _mode(item: Item) -> str:
    if item.grading is not None:
        return item.grading.failure_mode
    return not_graded(item.run) or "harness_error"


def _process(items: list[Item]) -> dict[str, Metric]:
    """Medians over the agent's runs; ``share_with_*`` are shares of runs. Both are taken over
    the runs that measured the thing: None is never read as zero or as "no"."""
    found = [i.grading.process for i in items if i.grading is not None and tally([i.graded]).runs]
    out: dict[str, Metric] = {}
    for name in ProcessMetrics.model_fields:
        values = [v for p in found if (v := getattr(p, name)) is not None]
        share = name in ("ran_tests", "retrieval_attempts")
        value = None
        if values:
            value = sum(map(bool, values)) / len(values) if share else float(median(values))
        out[f"share_with_{name}" if share else name] = Metric(
            value=rounded(value, 4), measured=len(values), runs=len(found)
        )
    return out


def _spot_check(campaign: str) -> str | None:
    """The "Summary" section of the campaign's spot-check file, as it was written."""
    path = config.REPO_ROOT / "checks" / f"{campaign}-spotcheck.md"
    if not path.is_file():
        return None
    found = re.search(
        r"^## Summary\n(.*?)(?=^## |\Z)", path.read_text(encoding="utf-8"), re.M | re.S
    )
    return found.group(1).strip() if found else None


def _data(source: Source) -> ReportData:
    headline = any(c.headline for c in source.campaigns)
    counted = [c for c in source.campaigns if c.headline or not headline]
    decisions_file = config.REPO_ROOT / "spike" / "decisions.json"
    decisions = load_decisions(decisions_file) if decisions_file.is_file() else {}
    in_doubt = {
        cfg.id
        for cfg in source.configs.values()
        if (d := decisions.get(cfg.agent)) is not None and d.terms == "doubt"
    }
    all_tasks = {t for c in source.campaigns for t in c.task_ids}
    dropped = _dropped_tasks(all_tasks)
    tasks = sorted({t for c in counted for t in c.task_ids} - dropped.keys())
    if unreadable := [t for t in tasks if t not in source.tasks]:
        raise ReportError(f"no task files for {', '.join(unreadable)}")
    configs = sorted({cfg.id for c in counted for cfg in c.configs} - in_doubt)
    ids = {c.id for c in counted}
    items = {
        c: [
            i
            for i in source.items
            if i.run.config_id == c and i.run.campaign in ids and i.run.task_id in tasks
        ]
        for c in configs
    }

    rows: dict[str, Row] = {}
    scores: dict[str, dict[str, TaskScore]] = {}
    for c in configs:
        rows[c], scores[c] = _row(source, counted, c, items[c], tasks)
    groups = {"pooled": rows}
    for slug in sorted({source.tasks[t].slug for t in tasks}):
        own = [t for t in tasks if source.tasks[t].slug == slug]
        groups[slug] = {c: _row(source, counted, c, items[c], own)[0] for c in configs}

    labels = {c: _label(source.configs[c], items[c]) for c in configs}
    cutoffs_file = config.REPO_ROOT / "data" / "model_cutoffs.yaml"
    cutoffs = load_cutoffs() if cutoffs_file.is_file() else []
    fresh: dict[str, dict[str, Row]] = {}
    for model in sorted({i.run.model_id_reported or "" for c in configs for i in items[c]}):
        if not any(model.startswith(cut.match) for cut in cutoffs):
            continue
        newer = [
            t for t in tasks if freshness(source.tasks[t].merged_at, model, cutoffs) == "fresh"
        ]
        fresh[model] = {c: _row(source, counted, c, items[c], newer)[0] for c in configs}
    weak = [t for t in tasks if source.tasks[t].labels.weak_tests]
    others = [t for t in tasks if t not in weak]
    without_weak = {
        c: _row(source, counted, c, items[c], others)[0] for c in configs if weak and others
    }

    set_aside = [
        t
        for t in tasks
        if (store.task_dir(t) / "validation.json").is_file() and store.read_validation(t).set_aside
    ]
    with_set_aside = {
        c: _row(
            source,
            counted,
            c,
            [_must_pass_set_aside(i, set(set_aside)) for i in items[c]],
            tasks,
        )[0]
        for c in configs
        if set_aside
    }
    left_out = {
        c: [
            i
            for i in source.items
            if i.run.config_id == c
            and i.run.campaign in ids
            and i.run.task_id in dropped
            and _countable(i)
            and not _set_aside(i)
        ]
        for c in configs
    }
    ran_dropped = sorted({i.run.task_id for found in left_out.values() for i in found})
    with_dropped = {
        c: _row(source, counted, c, items[c] + left_out[c], sorted(tasks + ran_dropped))[0]
        for c in configs
        if ran_dropped
    }
    unknown_training = sorted(
        {
            md.model_of(i.run, source.configs[c])
            for c in configs
            for i in items[c]
            if _counts(i)
            and (
                not any((i.run.model_id_reported or "").startswith(cut.match) for cut in cutoffs)
                or i.run.model_id_reported is None
            )
        }
    )

    modes = {
        c: {m: [_mode(i) for i in items[c]].count(m) for m in md.FAILURE_MODES} for c in configs
    }
    manifests = {c.id: _manifest(c.id) for c in source.campaigns}
    jobs = [
        Dropped(id=f"{d['task_id']}.{d['config_id']}", reason=d["reason"])
        for c in source.campaigns
        for d in _jsonl(config.REPO_ROOT / "campaigns" / c.id / "drops.jsonl")
    ]
    excluded = Excluded(
        campaigns=[
            Dropped(
                id=c.id,
                reason=_with_runs(
                    "not a headline campaign", [i for i in source.items if i.run.campaign == c.id]
                ),
            )
            for c in source.campaigns
            if c not in counted
        ],
        configs=[Dropped(id=c, reason="terms of use in doubt") for c in sorted(in_doubt)],
        tasks=[
            Dropped(
                id=t,
                reason=_with_runs(
                    reason,
                    [i for i in source.items if i.run.task_id == t and i.run.campaign in ids],
                ),
            )
            for t, reason in dropped.items()
        ],
        jobs=jobs,
        given_back=[
            Dropped(id=i.run.run_id, reason=i.run.given_back)
            for i in source.items
            if i.run.given_back is not None
        ],
        amendments=[a for c in source.campaigns for a in manifests[c.id][1]],
    )
    # A change too large to collect was never tested, so no two test runs agree on it.
    tested = sum(
        _counts(i) and i.grading is not None and i.grading.p2p_failed is not None
        for c in configs
        for i in items[c]
    )
    untested = sum(r.runs for r in rows.values()) - tested
    unstable = sum(r.unstable for r in rows.values())
    return ReportData(
        campaigns=[c.id for c in source.campaigns],
        headline=headline,
        made_up=_made_up(source.items, source.configs),
        manifests={c: sha for c, (sha, _) in manifests.items()},
        labels=labels,
        groups=groups,
        paired=[_pair(a, b, scores, rows) for a, b in combinations(configs, 2)],
        fresh=fresh,
        weak_tasks=weak,
        without_weak=without_weak,
        set_aside_tasks=set_aside,
        with_set_aside=with_set_aside,
        with_dropped=with_dropped,
        planned_passes=max(c.samples for c in counted),
        unknown_training=unknown_training,
        failure_modes=modes,
        process={c: _process(items[c]) for c in configs},
        grader=Agreement(
            agreeing=tested - unstable,
            double_graded=tested,
            unstable=unstable,
            not_tested=untested,
        ),
        excluded=excluded,
        spot_check={c.id: _spot_check(c.id) for c in counted},
    )


def _relative(path: Path, start: Path) -> str:
    return Path(os.path.relpath(path.resolve(), start.resolve())).as_posix()


@dataclass(frozen=True)
class Rendered:
    data: ReportData
    files: dict[str, bytes]  # by path under ``out``
    readme: bytes | None  # the whole README with its new block


def render_report(
    campaigns: list[str],
    runs_root: Path,
    out: Path,
    readme: Path | None,
    allow_synthetic: bool = False,
) -> Rendered:
    """Everything the report consists of, without writing it."""
    source = _load(campaigns, runs_root, allow_synthetic)
    data = _data(source)
    command = "tryout report" + "".join(f" --campaign {c}" for c in data.campaigns)
    where = _relative(out, config.REPO_ROOT)
    if where != "report":
        command += f" --out {shlex.quote(where)}"
    files = md.pages(source, data, out, command)
    summary = json.dumps(data.model_dump(mode="json"), indent=2) + "\n"
    files["summary.json"] = summary.encode()

    new_readme = None
    if readme is not None:
        text = readme.read_bytes().decode("utf-8")
        if text.count(START) != 1 or text.count(END) != 1 or text.index(START) > text.index(END):
            raise ReportError(f"{readme.name} needs one {START} line followed by one {END} line")
        block = md.readme_block(
            data,
            _relative(out, readme.parent),
            f"{command} --readme {shlex.quote(_relative(readme, config.REPO_ROOT))}",
        )
        before, after = text.split(START)[0], text.split(END)[1]
        new_readme = f"{before}{START}\n{block}{END}{after}".encode()
    return Rendered(data, files, new_readme)


def build_report(
    campaigns: list[str],
    runs_root: Path,
    out: Path,
    readme: Path | None,
    allow_synthetic: bool = False,
) -> ReportData:
    """Write the report under ``out``, and its results block into ``readme``.

    Nothing is written unless all of it can be. ``allow_synthetic`` is for tests of the report:
    the command line never sets it.
    """
    made = render_report(campaigns, runs_root, out, readme, allow_synthetic)
    for name, data in made.files.items():
        store.write_bytes_atomic(out / name, data)
    if readme is not None and made.readme is not None:
        store.write_bytes_atomic(readme, made.readme)
    return made.data
