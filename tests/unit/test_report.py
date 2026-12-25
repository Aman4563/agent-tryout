"""The report, built from the made-up runs in ``tests/fixtures/report``."""

# Ranges are written with an en dash.
# ruff: noqa: RUF001
from __future__ import annotations

import json
import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import get_args

import pytest
import yaml
from defusedxml import ElementTree
from markdown_it import MarkdownIt
from typer.testing import CliRunner

from tryout import config
from tryout.cli import app
from tryout.report import build as report_build
from tryout.report import md, svg
from tryout.report.build import (
    END,
    START,
    ReportError,
    api_equivalent_usd,
    build_report,
    render_report,
)
from tryout.report.check import check_report
from tryout.report.data import Price, ReportData
from tryout.schema import Event, FailureMode, ProcessMetrics, Usage
from tryout.secrets.redact import scan_tree
from tryout.stats.bootstrap import Paired
from tryout.stats.passk import Interval, TaskScore

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "report"
BOTH = ["made-up-main", "made-up-trial"]
LIMITS = {"budget_input": 9, "budget_output": 8, "context": 7, "output": 6}


def copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    shutil.copytree(FIXTURES, root)
    (root / "README.md").write_text(f"# Made up\n\nintro\n\n{START}\nold\n{END}\n\ntail\n")
    monkeypatch.setattr(config, "REPO_ROOT", root)
    return root


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return copy(tmp_path, monkeypatch)


def build(root: Path, readme: bool = True, campaigns: list[str] = BOTH) -> ReportData:
    return build_report(
        campaigns,
        root / "runs",
        root / "report",
        root / "README.md" if readme else None,
        allow_synthetic=True,
    )


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, ReportData]:
    """One build shared by the tests that only read it."""
    with pytest.MonkeyPatch.context() as patch:
        root = copy(tmp_path_factory.mktemp("built"), patch)
        return root, build(root)


def files(folder: Path) -> dict[str, bytes]:
    return {
        p.relative_to(folder).as_posix(): p.read_bytes()
        for p in sorted(folder.rglob("*"))
        if p.is_file()
    }


def edit_json(path: Path, change: Callable[[dict[str, object]], None]) -> None:
    data = json.loads(path.read_text())
    change(data)
    path.write_text(json.dumps(data))


def pretend_real(root: Path) -> None:
    """Take away both things that mark a made-up run: its record and the scripted agent."""
    for path in (root / "runs").rglob("run.json"):
        edit_json(path, lambda data: data.update(synthetic=False))
    for path in (root / "campaigns").glob("*.yaml"):
        doc = yaml.safe_load(path.read_text())
        for cfg in doc["configs"]:
            cfg.update(agent="opencode", endpoint="Some Host", limits=LIMITS)
        path.write_text(yaml.safe_dump(doc))


def test_report_refuses_synthetic_runs(repo: Path) -> None:
    result = CliRunner().invoke(app, ["report", "--campaign", "made-up-main"])
    assert result.exit_code == 1
    assert "synthetic runs cannot be reported" in result.output
    assert not (repo / "report").exists()
    with pytest.raises(ReportError, match="synthetic runs cannot be reported"):
        check_report(BOTH, repo / "runs", repo / "report", None)


def test_made_up_data_is_labelled_everywhere(built: tuple[Path, ReportData]) -> None:
    root, data = built
    assert data.made_up
    found = files(root / "report")
    for name, content in found.items():
        if name != "summary.json":
            assert b"Made-up data. No agent was run." in content, name
    assert json.loads(found["summary.json"])["made_up"] is True
    assert "Made-up data" in (root / "README.md").read_text()


def test_report_is_byte_stable(built: tuple[Path, ReportData], repo: Path) -> None:
    build(repo)
    assert files(repo / "report") == files(built[0] / "report")
    assert (repo / "README.md").read_bytes() == (built[0] / "README.md").read_bytes()


def test_rounding_hides_last_bit_float_noise(built: tuple[Path, ReportData], repo: Path) -> None:
    def nudge(data: dict[str, object]) -> None:
        data["wall_s"] = float(str(data["wall_s"])) + 1e-12
        usage = data["usage"]
        assert isinstance(usage, dict)
        if usage["cost_usd"] is not None:
            usage["cost_usd"] += 1e-12

    def nudge_process(data: dict[str, object]) -> None:
        process = data["process"]
        assert isinstance(process, dict)
        for name in ("tool_error_rate", "time_to_first_edit_s"):
            if process[name] is not None:
                process[name] += 1e-12

    for path in (repo / "runs").rglob("run.json"):
        edit_json(path, nudge)
    for path in (repo / "runs").rglob("grading.json"):
        edit_json(path, nudge_process)
    for path in (repo / "runs").rglob("trajectory.jsonl"):
        events = [json.loads(line) for line in path.read_text().splitlines()]
        path.write_text("".join(json.dumps(e | {"t": e["t"] + 1e-12}) + "\n" for e in events))
    build(repo)
    assert files(repo / "report") == files(built[0] / "report")


def test_counts_keep_unread_and_unstable_apart(built: tuple[Path, ReportData]) -> None:
    rows = built[1].groups["pooled"]
    a, b, c = rows["fake-a"], rows["fake-b"], rows["fake-c"]
    assert (a.solved, a.not_solved, a.unread, a.runs) == (7, 0, 1, 8)
    assert (b.solved, b.unstable) == (0, 1)
    assert (c.runs, c.not_counted, c.n_tasks) == (8, 1, 8)
    assert list(built[1].groups) == ["pooled", "alpha", "beta"]


def test_a_metric_is_taken_over_the_runs_it_was_measured_on(
    built: tuple[Path, ReportData],
) -> None:
    root, data = built
    # One of fake-a's eight runs has nothing measured, one of the other seven tried to fetch.
    some = data.process["fake-a"]
    assert (
        some["share_with_ran_tests"].value,
        some["share_with_ran_tests"].measured,
        some["share_with_ran_tests"].runs,
    ) == (
        1,
        7,
        8,
    )
    assert some["share_with_retrieval_attempts"].value == pytest.approx(1 / 7, abs=1e-4)
    assert some["share_with_retrieval_attempts"].measured == 7
    # None of fake-d's runs has anything measured.
    shares = {"ran_tests", "retrieval_attempts"}
    assert set(data.process["fake-d"]) == {
        f"share_with_{n}" if n in shares else n for n in ProcessMetrics.model_fields
    }
    for name, metric in data.process["fake-d"].items():
        assert (metric.value, metric.measured, metric.runs) == (None, 0, 8), name
    text = (root / "report" / "README.md").read_text()
    section = text.split("## Process")[1].split("\n## ")[0]
    rows = {line.split(" | ")[0].strip("| "): line for line in section.splitlines() if "|" in line}
    assert "| 0.1429 (7 of 8) |" in rows["share with retrieval attempts"]
    assert "| 1 (7 of 8) |" in rows["share with ran tests"]
    for name, line in rows.items():
        if name not in ("Measure", "---"):
            assert line.endswith("| not measured (0 of 8) |"), name


def test_a_run_page_says_what_was_not_measured(built: tuple[Path, ReportData]) -> None:
    folder = built[0] / "report" / "runs" / "made-up-main"
    page = (folder / "alpha-1.fake-d.s1.a1.md").read_text()
    section = page.split("## Process")[1].split("\n## ")[0]
    values = [line for line in section.splitlines() if line.startswith("| ")][2:]
    assert len(values) == len(ProcessMetrics.model_fields)
    assert all(line.endswith("| not measured |") for line in values)
    other = (folder / "alpha-1.fake-b.s1.a1.md").read_text()
    assert "| retrieval attempts | none |" in other


def test_an_unread_run_has_its_own_line_and_is_not_solved(
    built: tuple[Path, ReportData],
) -> None:
    root, data = built
    modes = data.failure_modes["fake-a"]
    assert (modes["resolved"], modes["unread"]) == (7, 1)
    row = data.groups["pooled"]["fake-a"]
    assert row.pass1 is not None and row.pass1.point == 0.875
    text = (root / "report" / "README.md").read_text()
    assert "| waiting for a person | 1 | 0 | 0 | 0 |" in text
    assert "| solved | 7 | 0 | 6 | 4 |" in text


def test_report_shows_grader_agreement(built: tuple[Path, ReportData]) -> None:
    root, data = built
    assert (data.grader.agreeing, data.grader.double_graded, data.grader.unstable) == (31, 32, 1)
    assert "Agreeing: 31 of 32. Unstable: 1." in (root / "report" / "README.md").read_text()


def test_every_row_labelled(built: tuple[Path, ReportData]) -> None:
    root, _ = built
    text = (root / "report" / "README.md").read_text()
    pooled = text.split("## All repos, weighted equally")[1].split("\n## ")[0]
    for letter in "abcd":
        row = next(x for x in pooled.splitlines() if x.startswith(f"| fake-{letter} |"))
        for part in ("| fake |", f"made-up-model-{letter}", "0.0-made-up", "2026-11-01 to"):
            assert part in row


def test_no_ranking_when_interval_includes_zero(built: tuple[Path, ReportData]) -> None:
    root, data = built
    assert list(data.groups["pooled"]) == ["fake-a", "fake-b", "fake-c", "fake-d"]
    silent = [p for p in data.paired if not p.distinguishable]
    assert silent and len(silent) < len(data.paired)
    for pair in silent:
        assert (pair.point, pair.lo, pair.hi, pair.wins, pair.losses) == (None,) * 5
    for pair in data.paired:
        if pair.distinguishable:
            assert pair.lo is not None and pair.lo > 0
    text = (root / "report" / "README.md").read_text()
    for pair in silent:
        row = next(x for x in text.splitlines() if x.startswith(f"| {pair.a} and {pair.b} |"))
        assert "too few tasks to tell" in row and "ahead" not in row and "[" not in row


def test_a_difference_is_oriented_towards_who_is_ahead(built: tuple[Path, ReportData]) -> None:
    pair = next(p for p in built[1].paired if {p.a, p.b} == {"fake-a", "fake-b"})
    assert (pair.a, pair.b, pair.wins, pair.losses) == ("fake-a", "fake-b", 7, 0)
    assert (pair.unread_a, pair.unread_b) == (1, 0)


def test_a_printed_interval_over_zero_silences_the_pair(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even if the other interval and the exact test would tell the two apart."""
    real = report_build.paired

    def unsure(a: dict[str, TaskScore], b: dict[str, TaskScore]) -> Paired:
        return real(a, b).model_copy(
            update={"distinguishable": True, "wide": Interval(point=0.5, lo=0.0, hi=0.9)}
        )

    monkeypatch.setattr(report_build, "paired", unsure)
    assert not any(pair.distinguishable for pair in build(repo).paired)
    assert "ahead of" not in (repo / "report" / "README.md").read_text()


def test_unknown_cost_and_nothing_solved(built: tuple[Path, ReportData]) -> None:
    root, data = built
    rows = data.groups["pooled"]
    assert rows["fake-d"].unknown_cost == ["beta-2"]
    assert rows["fake-d"].cost_per_resolved is None
    assert rows["fake-b"].cost_per_resolved is not None
    text = (root / "report" / "README.md").read_text()
    assert "fake-d has no known cost on: beta-2." in text
    assert "∞" in text
    summary = (root / "report" / "summary.json").read_text()
    assert ReportData.model_validate_json(summary) == data


def test_free_model_shows_api_equivalent(built: tuple[Path, ReportData], repo: Path) -> None:
    root, data = built
    # 6 solved of 8 runs at 0.1 + 0.04 USD each.
    row = data.groups["pooled"]["fake-c"]
    assert row.free and row.api_equivalent_per_resolved == pytest.approx(0.1867, abs=1e-4)
    assert "$0 (free model); API-equivalent $0.19" in (root / "report" / "README.md").read_text()
    (repo / "data" / "prices.yaml").unlink()
    build(repo)
    assert "$0 (free model); API-equivalent n/a" in (repo / "report" / "README.md").read_text()


def test_api_equivalent_needs_a_price_and_every_count() -> None:
    price = Price.model_validate(
        {"match": "m", "input_per_m": 1, "output_per_m": 2, "cache_read_per_m": 3,
         "cache_write_per_m": 4, "source": "x", "checked": "2026-11-01"}
    )  # fmt: skip
    longer = price.model_copy(update={"match": "m-1", "input_per_m": 10.0})
    usage = Usage(
        input_tokens=1_000_000, output_tokens=1_000_000, cache_read_tokens=0,
        cache_write_tokens=0, cost_usd=None, cost_source="unknown", model_ids=[],
        duration_ms=None, sources_agree=None,
    )  # fmt: skip
    assert api_equivalent_usd(usage, "m-2", [price, longer]) == 3
    assert api_equivalent_usd(usage, "m-1-x", [price, longer]) == 12
    assert api_equivalent_usd(usage, "other", [price]) is None
    missing = usage.model_copy(update={"cache_read_tokens": None})
    assert api_equivalent_usd(missing, "m", [price]) is None


def test_headline_excludes_nonheadline_items(repo: Path) -> None:
    decisions = json.loads((Path(__file__).parents[2] / "spike" / "decisions.json").read_text())
    decisions["agents"]["opencode"]["terms"] = "doubt"
    (repo / "spike").mkdir()
    (repo / "spike" / "decisions.json").write_text(json.dumps(decisions))
    for name in ("made-up-main", "made-up-trial"):
        path = repo / "campaigns" / f"{name}.yaml"
        doc = yaml.safe_load(path.read_text())
        for cfg in doc["configs"]:
            if cfg["id"] == "fake-d":
                cfg.update(agent="opencode", endpoint="Some Host", limits=LIMITS)
        path.write_text(yaml.safe_dump(doc))
    data = build(repo)
    for rows in data.groups.values():
        assert "fake-d" not in rows
    assert [d.id for d in data.excluded.configs] == ["fake-d"]
    assert [(d.id, d.reason) for d in data.excluded.tasks] == [
        ("alpha-9", "made-up: its image no longer builds"),
        ("beta-9", "flaky_f2p; runs left out: 3, solved: 0"),
    ]
    assert [d.id for d in data.excluded.jobs] == ["alpha-2.fake-b"]
    assert [d.id for d in data.excluded.campaigns] == ["made-up-trial"]
    # Neither the trial's run nor the dropped task's is counted.
    assert data.groups["pooled"]["fake-a"].runs == 8
    text = (repo / "report" / "README.md").read_text()
    excluded = text.split("## Excluded")[1]
    assert "made-up-trial" in excluded
    for item in (
        "fake-d",
        "alpha-9",
        "beta-9",
        "dropped job",
        "out of attempts",
        "| amendment | 2026-11-02 | made-up amendment |",
    ):
        assert item in excluded


def test_fresh_table_covers_only_newer_tasks(built: tuple[Path, ReportData]) -> None:
    fresh = built[1].fresh
    assert list(fresh) == ["made-up-model-a"]
    assert fresh["made-up-model-a"]["fake-b"].n_tasks == 4


def test_run_pages_escape_what_an_agent_wrote(built: tuple[Path, ReportData]) -> None:
    page = (built[0] / "report" / "runs" / "made-up-main" / "alpha-1.fake-a.s1.a1.md").read_text()
    # GitHub undoes escapes before it links addresses, so only a code span keeps them quiet.
    assert "| `pytest -q \\| tail -1 <script>` |" in page and "exit 1" in page
    assert "| `src/calc.py @nobody https://example.invalid` |" in page
    assert "````diff" in page  # the diff holds three backticks


def test_a_long_diff_is_cut(repo: Path) -> None:
    folder = repo / "runs" / "made-up-main" / "alpha-1.fake-a.s1.a1"
    (folder / "agent.diff").write_text("".join(f"+line {i}\n" for i in range(900)))
    build(repo, readme=False)
    page = (repo / "report" / "runs" / "made-up-main" / "alpha-1.fake-a.s1.a1.md").read_text()
    assert "+line 399" in page and "+line 400" not in page
    assert "Release asset `runs-made-up-main.tar.gz`" in page


def test_an_ungraded_run_stops_the_report(repo: Path) -> None:
    (repo / "runs" / "made-up-main" / "alpha-1.fake-a.s1.a1" / "grading.json").unlink()
    with pytest.raises(ValueError, match="has no grading"):
        build(repo)
    assert not (repo / "report").exists()


def test_check_ignores_paths_it_does_not_generate(repo: Path) -> None:
    build(repo)
    (repo / "report" / "pilot").mkdir()
    (repo / "report" / "pilot" / "README.md").write_text("other")
    (repo / "report" / "manifest.json").write_text("{}")
    args = (BOTH, repo / "runs", repo / "report", repo / "README.md")
    assert check_report(*args, allow_synthetic=True) == []
    # Without the README, its block is not looked at, and the pages are the same.
    assert check_report(BOTH, repo / "runs", repo / "report", None, allow_synthetic=True) == []


def test_check_detects_edited_number(repo: Path) -> None:
    build(repo)
    page = repo / "report" / "README.md"
    page.write_text(page.read_text().replace("Agreeing: 31", "Agreeing: 32"))
    (repo / "report" / "figures" / "paired.svg").unlink()
    readme = repo / "README.md"
    readme.write_text(readme.read_text().replace("made-up-model-a", "made-up-model-z"))
    stale = check_report(BOTH, repo / "runs", repo / "report", readme, allow_synthetic=True)
    assert stale == sorted(
        [str(page), str(repo / "report" / "figures" / "paired.svg"), str(readme)]
    )


def test_readme_block_replaced_only_between_markers(repo: Path) -> None:
    build(repo)
    text = (repo / "README.md").read_text()
    assert text.startswith(f"# Made up\n\nintro\n\n{START}\n")
    assert text.endswith(f"\n{END}\n\ntail\n")
    assert "\nold\n" not in text and "report/figures/pass1.svg" in text


@pytest.mark.parametrize("text", ["no markers", f"{END}\n{START}", f"{START}\n{START}\n{END}"])
def test_a_readme_without_one_pair_of_markers_is_left_alone(repo: Path, text: str) -> None:
    (repo / "README.md").write_text(text)
    with pytest.raises(ReportError, match="needs one"):
        build(repo)
    assert (repo / "README.md").read_text() == text
    assert not (repo / "report").exists()


def test_the_command_regenerates_a_real_report(repo: Path) -> None:
    """Runs that are not synthetic, to see the footer and the command line itself."""
    pretend_real(repo)
    args = ["report", "--campaign", "made-up-main", "--out", "report/x"]
    assert CliRunner().invoke(app, [*args, "--readme", "README.md"]).exit_code == 0
    page = (repo / "report" / "x" / "README.md").read_text()
    assert page.endswith("Regenerate with `tryout report --campaign made-up-main --out report/x`\n")
    assert "Made-up" not in page
    assert "--out report/x --readme README.md`" in (repo / "README.md").read_text()
    assert CliRunner().invoke(app, [*args, "--check"]).exit_code == 0
    (repo / "report" / "x" / "README.md").write_text("edited")
    result = CliRunner().invoke(app, [*args, "--check"])
    assert result.exit_code == 1 and "README.md" in result.output


def test_every_generated_link_resolves(built: tuple[Path, ReportData]) -> None:
    root, _ = built
    for page in (root / "report").rglob("*.md"):
        for target in re.findall(r"\]\(([^)]+)\)", page.read_text()):
            if not target.startswith("https://"):
                assert (page.parent / target).is_file(), f"{page}: {target}"


def test_svg_parses(built: tuple[Path, ReportData]) -> None:
    figures = sorted((built[0] / "report" / "figures").glob("*.svg"))
    assert [f.name for f in figures] == [
        "cost_vs_pass.svg",
        "failure_modes.svg",
        "paired.svg",
        "pass1.svg",
    ]
    for figure in figures:
        tree = ElementTree.fromstring(figure.read_bytes())
        assert tree.get("width") == "720"
        assert tree.findall(".//{http://www.w3.org/2000/svg}title"), figure.name


def test_report_output_scans_clean(built: tuple[Path, ReportData]) -> None:
    assert scan_tree(built[0] / "report", []) == []


def test_render_writes_nothing(repo: Path) -> None:
    render_report(BOTH, repo / "runs", repo / "report", None, allow_synthetic=True)
    assert not (repo / "report").exists()


MAIN = Path("runs") / "made-up-main"
RUN_A = "alpha-1.fake-a.s1.a1"
NOT_SOLVED = {"verdict": "not_solved", "failure_mode": "incomplete"}


def add_run(root: Path, name: str, grading: dict[str, object], **changes: object) -> Path:
    """One more run: a copy of the first one with these changes to its record and its grading."""
    folder = root / MAIN / name
    shutil.copytree(root / MAIN / RUN_A, folder)
    edit_json(folder / "run.json", lambda data: data.update(run_id=name, **changes))
    edit_json(folder / "grading.json", lambda data: data.update(run_id=name, **grading))
    return folder


def test_the_headline_is_a_mean_over_tasks_and_then_over_repos(repo: Path) -> None:
    """With one run for each task and repos of equal size, simpler and wrong rates look the same."""
    for n in (2, 3, 4):
        shutil.rmtree(repo / MAIN / f"beta-{n}.fake-a.s1.a1")
    add_run(repo, "alpha-1.fake-a.s2.a1", NOT_SOLVED, sample=2)
    rate = build(repo).groups["pooled"]["fake-a"].pass1
    # alpha: (1/2 + 1 + 1 + 1) / 4, beta: 1. Five of the six runs are solved, which is 83%.
    assert rate is not None and (rate.point, rate.lo, rate.hi) == (0.9375, 0.474, 0.9934)


def test_what_is_missing_is_said_beside_the_number(repo: Path) -> None:
    path = repo / "campaigns" / "made-up-main.yaml"
    path.write_text(path.read_text().replace("samples: 1", "samples: 3"))
    shutil.rmtree(repo / MAIN / "beta-1.fake-a.s1.a1")
    build(repo)
    for page in ("README.md", "report/README.md"):
        text = (repo / page).read_text()
        row = next(line for line in text.splitlines() if line.startswith("| fake-a |"))
        assert "| 7 of 24 planned |" in row, page
        assert "fake-a has no usable run on: beta-1." in text
        assert "waiting for a person: 1 of 7 runs" in text and "pass@1 would be 100% [" in text


def test_a_trial_is_called_one_wherever_its_numbers_are(repo: Path) -> None:
    build(repo, campaigns=["made-up-trial"])
    for page in ("README.md", "report/README.md"):
        assert "Trial runs, not a result to quote." in (repo / page).read_text()


def test_a_rate_limited_run_has_its_own_line(repo: Path) -> None:
    folder = add_run(repo, "alpha-1.fake-a.s1.a2", {}, attempt=2, exit="rate_limited")
    (folder / "grading.json").unlink()
    modes = build(repo).failure_modes["fake-a"]
    assert (modes["rate_limited"], modes["harness_error"], modes["resolved"]) == (1, 0, 7)


GIVEN_BACK = "the model's service failed at the end of the run"


def test_a_run_that_was_given_back_is_told_with_its_reason(repo: Path) -> None:
    name = "alpha-1.fake-a.s1.a2"
    folder = add_run(repo, name, {}, attempt=2, exit="provider_failed", given_back=GIVEN_BACK)
    (folder / "grading.json").unlink()
    data = build(repo)
    assert data.failure_modes["fake-a"]["given_back"] == 1
    assert data.groups["pooled"]["fake-a"].runs == 8, "as without it"
    text = (repo / "report" / "README.md").read_text()
    assert "| run again (not counted) | 1 | 0 | 0 | 0 |" in text
    assert f"| run made again | {name} | {GIVEN_BACK} |" in text.split("## Excluded")[1]
    page = (repo / "report" / MAIN / f"{name}.md").read_text()
    assert f"| not counted, because | {GIVEN_BACK} |" in page


def test_a_fault_of_ours_is_told_on_the_runs_page(repo: Path) -> None:
    name = "alpha-1.fake-a.s1.a2"
    why = "relay_failed: the relay did not stop cleanly"
    folder = add_run(repo, name, {}, attempt=2, exit="harness_error", harness_reason=why)
    (folder / "grading.json").unlink()
    build(repo)
    page = (repo / "report" / MAIN / f"{name}.md").read_text()
    assert "| not counted, because | relay\\_failed: the relay did not stop cleanly |" in page


def test_a_run_that_counts_without_its_change_says_why(repo: Path) -> None:
    why = "secret_text_again: the second time in this job, so this run counts: made up"
    folder = repo / MAIN / RUN_A
    edit_json(folder / "run.json", lambda data: data.update(exit="over_limit", harness_reason=why))
    untested = NOT_SOLVED | {"failure_mode": "over_limit", "f2p_passed": 0, "p2p_failed": None}
    edit_json(folder / "grading.json", lambda data: data.update(untested))
    build(repo)
    page = (repo / "report" / MAIN / f"{RUN_A}.md").read_text()
    assert f"| ended so, because | {why.replace('_', chr(92) + '_')} |" in page
    other = (repo / "report" / MAIN / "alpha-2.fake-a.s1.a1.md").read_text()
    assert "ended so, because" not in other


def test_every_failure_mode_has_a_line(built: tuple[Path, ReportData]) -> None:
    assert set(get_args(FailureMode)) <= set(md.FAILURE_MODES)
    chart = (built[0] / "report" / "figures" / "failure_modes.svg").read_text()
    # Every run of the agent is in some part of its bar.
    for config_id, row in built[1].groups["pooled"].items():
        parts = re.findall(rf"<title>{config_id}, [^:]+: (\d+)</title>", chart)
        assert sum(map(int, parts)) == row.runs, config_id
    assert len(svg.SERIES) == 8  # the checked palette, and no colour beyond it


def test_a_solved_run_that_hit_a_limit_is_told(repo: Path) -> None:
    edit_json(repo / MAIN / RUN_A / "run.json", lambda data: data.update(exit="timeout"))
    other = repo / MAIN / "alpha-2.fake-a.s1.a1" / "run.json"
    edit_json(other, lambda data: data.update(exit="error"))  # not a limit
    build(repo)
    for page in ("README.md", "report/README.md"):
        text = (repo / page).read_text()
        assert "fake-a, solved although the run had hit a limit: 2 of 7 (timeout 2)." in text


def test_the_chart_draws_the_interval_that_the_table_prints(
    built: tuple[Path, ReportData],
) -> None:
    text = (built[0] / "report" / "figures" / "pass1.svg").read_text()
    mark = text.split("<title>fake-a: 88% [54")[1].split("</g>")[0]
    whisker = re.search(r'<line x1="([0-9.]+)" y1="[0-9.]+" x2="([0-9.]+)"', mark)
    # 0.5426 and 0.9772 of the 340 pixels that start at 210.
    assert whisker is not None and whisker.groups() == ("394.5", "542.2")


def test_the_page_of_an_unread_run_does_not_say_solved(built: tuple[Path, ReportData]) -> None:
    page = (built[0] / "report" / MAIN / "beta-4.fake-a.s1.a1.md").read_text()
    assert "| outcome | passes, not yet read by a person |" in page
    assert "| solved |" not in page


def test_a_verdict_and_a_failure_mode_that_disagree_stop_the_report(repo: Path) -> None:
    edit_json(repo / MAIN / RUN_A / "grading.json", lambda data: data.update(failure_mode="unread"))
    with pytest.raises(ReportError, match="disagree"):
        build(repo)


@pytest.mark.parametrize("mark", ["record", "agent"])
def test_one_made_up_run_or_the_scripted_agent_is_enough(repo: Path, mark: str) -> None:
    pretend_real(repo)
    if mark == "record":
        edit_json(repo / MAIN / RUN_A / "run.json", lambda data: data.update(synthetic=True))
    else:
        path = repo / "campaigns" / "made-up-main.yaml"
        path.write_text(path.read_text().replace("agent: opencode", "agent: fake", 1))
    result = CliRunner().invoke(app, ["report", "--campaign", "made-up-main"])
    assert result.exit_code == 1 and "synthetic runs cannot be reported" in result.output


def test_check_lists_pages_that_no_run_made(repo: Path) -> None:
    build(repo)
    made = [repo / "report" / MAIN / "alpha-1.fake-a.s9.a1.md", repo / "report/tasks/alpha-99.md"]
    for path in made:
        path.write_text("| outcome | solved |")
    found = check_report(BOTH, repo / "runs", repo / "report", None, allow_synthetic=True)
    assert found == sorted(map(str, made))


def test_a_secret_in_a_run_stops_the_command(repo: Path) -> None:
    pretend_real(repo)
    secret = "gh" + "p_" + "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3zA5"
    path = repo / MAIN / RUN_A / "trajectory.jsonl"
    first = json.loads(path.read_text().splitlines()[0])
    path.write_text(json.dumps(first | {"kind": "tool_call", "input": f"export T={secret}"}) + "\n")
    result = CliRunner().invoke(app, ["report", "--campaign", "made-up-main"])
    assert result.exit_code == 1 and "may hold a secret" in result.output
    assert secret not in result.output and not (repo / "report").exists()


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("a | b", "`a \\| b`"),
        ("`x`", "`` `x` ``"),
        ("one\n| two |", "`one \\| two \\|`"),
        ("solved \u202e x", "`solved   x`"),
        (" ", ""),
    ],
)
def test_untrusted_text_is_a_code_span(text: str, shown: str) -> None:
    assert md.code(text) == shown


PAGE = FIXTURES.parent / "report-page"


def first_screen(root: Path) -> str:
    """What stands above the first section of the report."""
    return (root / "report" / "README.md").read_text().split("\n## ")[0]


def headline_row(root: Path, config_id: str) -> list[str]:
    line = next(x for x in first_screen(root).splitlines() if x.startswith(f"| {config_id} |"))
    return [cell.strip() for cell in line.strip("|").split(" | ")]


def test_the_first_screen_has_every_rate_that_changes_the_reading(
    built: tuple[Path, ReportData],
) -> None:
    root, data = built
    row = headline_row(root, "fake-a")
    # The headline, then if the waiting run were accepted, then with the dropped task's run.
    assert [cell.split("%")[0] for cell in row[1:4]] == ["88", "100", "80"]
    assert row[4] == "8 of 24 planned"
    top = first_screen(root)
    assert "**Not final.**" in top and "1 run waits for a person" in top
    assert "32 of 96 planned runs are in" in top
    assert "counts as not solved" in top
    assert data.with_dropped["fake-a"].runs == 9
    # A stranger can tell how big the test is, what was dropped and that this is no ranking.
    assert "over 8 tasks" in top and "each task is to be run 3 times" in top
    assert r"beta-9 (flaky\_f2p; runs left out: 3, solved: 0)" in top
    assert "alpha-9" not in top  # dropped before any run: it changes no number
    assert "not ranked" in top and "no known cost" not in top
    block = (root / "README.md").read_text()
    assert "**Not final.**" in block and "| 88% [54–98] | 100% [" in block


def test_without_weak_tests_and_with_set_aside_tests(built: tuple[Path, ReportData]) -> None:
    root, data = built
    assert data.weak_tasks == ["alpha-1", "beta-1"]
    assert data.set_aside_tasks == ["beta-2"]
    rates = {
        name: rows["fake-a"].pass1.point if rows["fake-a"].pass1 else None
        for name, rows in (("weak", data.without_weak), ("aside", data.with_set_aside))
    }
    assert rates == {"weak": 0.8333, "aside": 0.875}
    aside = data.with_set_aside["fake-c"].pass1
    assert aside is not None and aside.point == 0.625  # one solved run fails a set-aside test
    assert data.groups["pooled"]["fake-c"].pass1 is not None
    text = (root / "report" / "README.md").read_text()
    section = text.split("## Other ways to count")[1].split("\n## ")[0]
    row = next(line for line in section.splitlines() if line.startswith("| fake-c |"))
    assert row.startswith("| fake-c | 75% [") and "| 63% [" in row


def test_a_set_aside_result_that_could_not_tell_is_not_a_pass(repo: Path) -> None:
    run = repo / MAIN / "beta-2.fake-a.s1.a1" / "grading.json"
    edit_json(run, lambda data: data.update(set_aside_failed=None))
    rows = build(repo).with_set_aside
    assert rows["fake-a"].solved == 6


def test_every_new_ending_has_its_line(built: tuple[Path, ReportData]) -> None:
    modes = built[1].failure_modes["fake-d"]
    for mode in ("over_limit", "out_of_budget", "refused", "tests_hung"):
        assert modes[mode] == 1, mode
    assert built[1].failure_modes["fake-c"]["out_of_memory"] == 1
    assert set(md.FAILURE_MODES) == set(get_args(FailureMode))


def test_what_the_test_was_run_with_is_shown(built: tuple[Path, ReportData]) -> None:
    text = (built[0] / "report" / "README.md").read_text()
    section = text.split("## To repeat the test")[1].split("\n## ")[0]
    for said in (
        "| planned runs of each task | 3 |",
        "| time limit of a run | 1800 s |",
        "| time limit of the tests | 600 s |",
        "`" + "0" * 64 + "`",
        "0.0-made-up sha256 " + "f" * 64,
        "sha256:" + "c" * 64,
        "| fake-a: hosted by | `Made-up Host` |",
        "| fake-a: token budget, in and out | 2000000 and 200000 |",
        "| fake-a: context and output limit | 128000 and 16000 |",
        "| fake-c: hosted by | not recorded |",
        "| fake-c: token budget, in and out | not recorded |",
    ):
        assert said in section, said
    page = (built[0] / "report" / MAIN / "alpha-1.fake-a.s1.a1.md").read_text()
    assert "| input tokens | 100000 |" in page and "c" * 64 in page
    task = (built[0] / "report" / "tasks" / "alpha-1.md").read_text()
    assert "a" * 40 in task


@pytest.mark.parametrize("missing", ["limits", "endpoint"])
def test_a_headline_campaign_with_a_hosted_model_needs_limits_and_endpoint(
    repo: Path, missing: str
) -> None:
    pretend_real(repo)
    path = repo / "campaigns" / "made-up-main.yaml"
    doc = yaml.safe_load(path.read_text())
    doc["configs"][0][missing] = None
    path.write_text(yaml.safe_dump(doc))
    with pytest.raises(ReportError, match=r"fake-a.*token limits and endpoint"):
        build(repo, campaigns=["made-up-main"])
    doc["headline"] = False
    path.write_text(yaml.safe_dump(doc))
    build(repo, campaigns=["made-up-main"])
    assert "not recorded" in (repo / "report" / "README.md").read_text()


@pytest.mark.parametrize("address", ["https://api.example.invalid", "api.example.invalid", "a/b"])
def test_an_endpoint_that_is_an_address_stops_the_report(repo: Path, address: str) -> None:
    """A service's address can hold an account. Nothing that looks like one is published."""
    path = repo / "campaigns" / "made-up-main.yaml"
    doc = yaml.safe_load(path.read_text())
    doc["configs"][0]["endpoint"] = address
    path.write_text(yaml.safe_dump(doc))
    with pytest.raises(ReportError, match=r"endpoint must be a plain name") as error:
        build(repo, campaigns=["made-up-main"])
    assert address not in str(error.value)


def test_too_few_tasks_to_tell(built: tuple[Path, ReportData]) -> None:
    for name in ("README.md", "figures/paired.svg"):
        text = (built[0] / "report" / name).read_text()
        assert "too few tasks to tell" in text and "no detectable" not in text


def test_every_model_with_unknown_training_data_is_named(built: tuple[Path, ReportData]) -> None:
    text = (built[0] / "report" / "README.md").read_text()
    assert "not known here for `made-up-model-b`, `made-up-model-c`, `made-up-model-d`" in text


def test_an_ungraded_run_of_a_dropped_task_does_not_stop_the_report(repo: Path) -> None:
    (repo / MAIN / "beta-9.fake-a.s1.a1" / "grading.json").unlink()
    data = build(repo)
    assert data.with_dropped["fake-a"].runs == 8
    assert (
        "runs left out: 3, solved: 0, never graded: 1" in [d.reason for d in data.excluded.tasks][1]
    )


def test_with_one_agent_there_is_nothing_to_compare(repo: Path) -> None:
    build(repo, campaigns=["made-up-trial"])
    text = (repo / "report" / "README.md").read_text()
    assert "## Differences" not in text and "## Cost" not in text
    assert "## All repos" not in text
    assert sorted(p.name for p in (repo / "report" / "figures").iterdir()) == [
        "failure_modes.svg",
        "pass1.svg",
    ]


def test_the_pages_of_runs_are_not_ignored() -> None:
    root = Path(__file__).resolve().parents[2]
    ignored = subprocess.run(
        ["git", "-C", str(root), "check-ignore", "-q", "report/runs/r1/a.md"], check=False
    )
    assert ignored.returncode == 1
    raw = subprocess.run(
        ["git", "-C", str(root), "check-ignore", "-q", "runs/r1/a/run.json"], check=False
    )
    assert raw.returncode == 0


def test_no_hostile_text_leaves_its_code_span(built: tuple[Path, ReportData]) -> None:
    """Read back as Markdown: what an agent wrote is never a link, a picture or markup."""
    for page in (built[0] / "report").rglob("*.md"):
        for token in MarkdownIt("gfm-like", {"linkify": False}).parse(page.read_text()):
            for child in token.children or []:
                if child.type == "link_open":
                    target = str(child.attrGet("href"))
                    assert "evil" not in target and "example.invalid" not in target, page
                assert child.type != "html_inline", (page, child.content)
    text = (built[0] / "report" / MAIN / "alpha-1.fake-a.s1.a1.md").read_text()
    row = next(line for line in text.splitlines() if "[click]" in line)
    cells = [t for t in MarkdownIt("gfm-like", {"linkify": False}).parse(
        "|a|b|c|d|e|\n|-|-|-|-|-|\n" + row + "\n") if t.type == "td_open"]  # fmt: skip
    assert len(cells) == 5


def test_the_kept_page_is_what_these_runs_give(built: tuple[Path, ReportData]) -> None:
    """``scripts/make_report_fixtures.py`` writes it, for reading where Markdown is rendered."""
    assert files(PAGE) == files(built[0] / "report")


def test_a_free_agent_that_solved_nothing_shows_no_price(repo: Path) -> None:
    for path in (repo / MAIN).glob("*.fake-c.*/grading.json"):
        edit_json(path, lambda data: data.update(NOT_SOLVED, review=[]))
    build(repo)
    row = headline_table_row(repo, "fake-c", "## alpha")
    assert "$0 (free model); nothing solved" in row and "API-equivalent" not in row


def test_a_model_that_was_only_asked_for_is_called_that(repo: Path) -> None:
    for path in (repo / MAIN).glob("*.fake-b.*/run.json"):
        edit_json(path, lambda data: data.update(model_id_reported=None))
    assert build(repo).labels["fake-b"].model_id == "made-up-model-b (asked for, not reported)"


def headline_table_row(root: Path, config_id: str, section: str) -> str:
    text = (root / "report" / "README.md").read_text().split(f"\n{section}\n")[1]
    return next(line for line in text.splitlines() if line.startswith(f"| {config_id} |"))


def test_tests_that_were_not_run_are_not_shown_as_none_failing(repo: Path) -> None:
    """A change too large to collect: nothing ran, which is not the same as nothing failed."""
    path = repo / MAIN / RUN_A / "grading.json"
    edit_json(
        path,
        lambda data: data.update(
            NOT_SOLVED, failure_mode="over_limit", f2p_passed=0, p2p_failed=None
        ),
    )
    build(repo)
    page = (repo / "report" / MAIN / f"{RUN_A}.md").read_text()
    for row in ("fail-to-pass tests passed", "kept tests failing", "set-aside tests failing"):
        assert f"| {row} | not tested |" in page, row
    other = (repo / "report" / MAIN / "alpha-2.fake-a.s1.a1.md").read_text()
    assert "| kept tests failing | 0 |" in other


def test_a_run_at_a_limit_is_counted_by_its_exit_whatever_its_ending(repo: Path) -> None:
    """A run can hit a limit, pass every test and be turned down: it reads "refused"."""
    run = repo / MAIN / "alpha-1.fake-d.s1.a1" / "run.json"  # the fixture's over_limit run
    assert json.loads(run.read_text())["exit"] == "over_limit"
    refused = repo / MAIN / "alpha-1.fake-d.s1.a1" / "grading.json"
    before = build(repo).groups["pooled"]["fake-d"].at_limit
    edit_json(refused, lambda data: data.update(failure_mode="refused", refused_because="made up"))
    data = build(repo)
    assert data.groups["pooled"]["fake-d"].at_limit == before == 2
    assert data.failure_modes["fake-d"]["over_limit"] == 0
    text = (repo / "report" / "README.md").read_text()
    assert "| of all these: had hit a limit | 1 | 1 | 1 | 2 |" in text


@pytest.mark.skipif(
    "log_incomplete" not in get_args(Event.model_fields["kind"].annotation),
    reason="no log reader marks an unfinished log yet",
)
def test_a_log_that_was_not_read_to_its_end_is_said_to_be_one(repo: Path) -> None:
    folder = repo / MAIN / RUN_A
    path = folder / "trajectory.jsonl"
    last = json.loads(path.read_text().splitlines()[-1])
    with path.open("a") as log:
        log.write(json.dumps(last | {"kind": "log_incomplete", "tool": None}) + "\n")
    edit_json(folder / "grading.json", lambda data: data.update(log_complete=False))
    build(repo)
    page = (repo / "report" / MAIN / f"{RUN_A}.md").read_text()
    assert "| agent log read to its end | no |" in page
    assert "this list may be incomplete" in page


def test_a_log_that_we_cut_off_is_not_taken_for_whole(repo: Path) -> None:
    folder = repo / MAIN / RUN_A
    path = folder / "trajectory.jsonl"
    last = json.loads(path.read_text().splitlines()[-1])
    with path.open("a") as log:
        log.write(json.dumps(last | {"kind": "log_cut", "tool": None}) + "\n")
    edit_json(folder / "run.json", lambda data: data.update(log_cut=True))
    build(repo)
    page = (repo / "report" / MAIN / f"{RUN_A}.md").read_text()
    assert "| agent log's last line | cut off when we stopped the agent |" in page
    assert "its last step may be missing here" in page
    other = (repo / "report" / MAIN / "alpha-1.fake-b.s1.a1.md").read_text()
    assert "last line" not in other and "may be missing" not in other


def test_a_dropped_job_does_not_leave_the_report_unfinished_for_ever(repo: Path) -> None:
    """With one pass planned, and every run in or dropped, nothing is still to come."""
    campaign = repo / "campaigns" / "made-up-main.yaml"
    campaign.write_text(campaign.read_text().replace("samples: 3", "samples: 1"))
    (repo / MAIN / "alpha-2.fake-b.s1.a1" / "grading.json").unlink()
    edit_json(
        repo / MAIN / "alpha-2.fake-b.s1.a1" / "run.json", lambda d: d.update(exit="harness_error")
    )
    reading = repo / MAIN / "beta-4.fake-a.s1.a1" / "grading.json"
    edit_json(reading, lambda data: data.update(NOT_SOLVED, review=[]))
    data = build(repo)
    assert data.groups["pooled"]["fake-b"].dropped_runs == 1
    top = first_screen(repo)
    assert "Not final" not in top
    assert "31 of 32 planned runs are in, 1 dropped" in top
    assert "| 7 of 8 planned, 1 dropped |" in top
    (repo / "campaigns" / "made-up-main" / "drops.jsonl").unlink()
    build(repo)
    assert "**Not final.** 31 of 32 planned runs are in." in first_screen(repo)


def test_the_mean_says_over_how_many_tasks_it_is_taken(repo: Path) -> None:
    for letter in "abcd":
        shutil.rmtree(repo / MAIN / f"beta-1.fake-{letter}.s1.a1")
    build(repo)
    for page in ("README.md", "report/README.md"):
        assert (
            "averaged over the 7 of 8 tasks that have a run to count" in (repo / page).read_text()
        )


def test_a_run_that_never_got_a_reply_does_not_name_a_second_model(repo: Path) -> None:
    folder = add_run(
        repo, "alpha-1.fake-a.s1.a2", {}, attempt=2, exit="rate_limited", model_id_reported=None
    )
    (folder / "grading.json").unlink()
    data = build(repo)
    assert data.labels["fake-a"].model_id == "made-up-model-a"
    assert data.unknown_training == ["made-up-model-b", "made-up-model-c", "made-up-model-d"]


def test_a_result_without_a_test_run_agrees_with_nothing(repo: Path) -> None:
    path = repo / MAIN / RUN_A / "grading.json"
    untested = NOT_SOLVED | {"failure_mode": "over_limit", "f2p_passed": 0, "p2p_failed": None}
    edit_json(path, lambda data: data.update(untested))
    grader = build(repo).grader
    assert (grader.agreeing, grader.double_graded, grader.not_tested) == (30, 31, 1)
    assert "Agreeing: 30 of 31." in (repo / "report" / "README.md").read_text()
    assert "| unstable | not tested |" in (repo / "report" / MAIN / f"{RUN_A}.md").read_text()


def test_waiting_runs_of_a_dropped_task_are_told(repo: Path) -> None:
    waits = {"verdict": "unread", "failure_mode": "unread", "review": ["odd"]}
    path = repo / MAIN / "beta-9.fake-c.s1.a1" / "grading.json"
    edit_json(path, lambda data: data.update(waits))
    read = repo / MAIN / "beta-4.fake-a.s1.a1" / "grading.json"
    edit_json(read, lambda data: data.update(NOT_SOLVED, review=[]))
    build(repo)
    top = first_screen(repo)
    assert "**Not final.** 1 run of a dropped task waits for a person" in top
    assert "runs left out: 3, solved: 0, waiting for a person: 1" in top
    assert "fake-c: 1 of these runs passed the tests" in top and "would be 78% [" in top


def test_every_campaign_has_its_own_line_above_its_settings(
    built: tuple[Path, ReportData],
) -> None:
    text = (built[0] / "report" / "README.md").read_text()
    for name in BOTH:
        assert f"\n\n{name}:\n\n| What | Value |" in text


def test_tasks_older_than_the_training_data_are_told(repo: Path) -> None:
    path = repo / "data" / "model_cutoffs.yaml"
    build(repo)
    said = "The fixes of the other 4 of 8 tasks may have been public"
    assert said in (repo / "report" / "README.md").read_text()
    path.write_text(path.read_text().replace("2026-06", "2026-12"))
    build(repo)
    text = (repo / "report" / "README.md").read_text()
    assert "the other 8 of 8 tasks may have been public" in text and "No task is newer." in text


def test_every_waiting_run_of_a_task_counts_if_accepted(repo: Path) -> None:
    waits = {"verdict": "unread", "failure_mode": "unread", "review": ["odd"]}
    for name, changes in ((RUN_A, waits), ("s2", waits), ("s3", NOT_SOLVED)):
        if name == RUN_A:
            edit_json(repo / MAIN / RUN_A / "grading.json", lambda data: data.update(waits))
        else:
            add_run(
                repo, f"alpha-1.fake-a.{name}.a1", {"review": []} | changes, sample=int(name[1])
            )
    row = build(repo).groups["alpha"]["fake-a"]
    assert row.pass1 is not None and row.pass1_if_accepted is not None
    # The other three tasks are solved; this one 0 of 3 times, and 2 of 3 if both were accepted.
    assert (row.pass1.point, row.pass1_if_accepted.point) == (0.75, 0.9167)


def test_a_waiting_run_at_a_limit_is_not_told_as_solved(repo: Path) -> None:
    path = repo / MAIN / "beta-4.fake-a.s1.a1" / "run.json"
    edit_json(path, lambda data: data.update(exit="oom"))
    row = build(repo).groups["pooled"]["fake-a"]
    assert (row.solved_at_limit, row.at_limit) == ({"timeout": 1}, 2)


@pytest.mark.parametrize("text", ["x`", "`x", "a ``` b``", "``"])
def test_backticks_at_either_end_stay_inside_the_span(text: str) -> None:
    inline = MarkdownIt("gfm-like", {"linkify": False}).parse(md.code(text))[1].children or []
    assert [(child.type, child.content) for child in inline] == [("code_inline", text)]


def test_tokens_that_nobody_counted_are_not_zero(repo: Path) -> None:
    path = repo / MAIN / RUN_A / "run.json"
    names = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
    edit_json(path, lambda data: data["usage"].update(dict.fromkeys(names)))  # type: ignore[attr-defined]
    build(repo)
    page = (repo / "report" / MAIN / f"{RUN_A}.md").read_text()
    for name in names:
        shown = name.removesuffix("_tokens").replace("_", " ")
        assert f"| {shown} tokens | not measured |" in page


def test_a_trials_dropped_jobs_are_not_the_headlines(repo: Path) -> None:
    folder = repo / "campaigns" / "made-up-trial"
    folder.mkdir()
    line = json.loads((repo / "campaigns" / "made-up-main" / "drops.jsonl").read_text())
    line |= {"job_id": "another", "task_id": "alpha-1", "config_id": "fake-a"}
    (folder / "drops.jsonl").write_text(json.dumps(line) + "\n")
    assert build(repo).groups["pooled"]["fake-a"].dropped_runs == 0


def test_the_api_equivalent_counts_every_run_of_a_task(repo: Path) -> None:
    folder = repo / MAIN / "alpha-2.fake-c.s2.a1"
    shutil.copytree(repo / MAIN / "alpha-2.fake-c.s1.a1", folder)
    for name in ("run.json", "grading.json"):
        edit_json(folder / name, lambda data: data.update(run_id=folder.name))
    edit_json(folder / "run.json", lambda data: data.update(sample=2))
    row = build(repo).groups["alpha"]["fake-c"]
    # Five runs at 0.14 USD each, four of them solved.
    assert row.api_equivalent_per_resolved == 0.175
