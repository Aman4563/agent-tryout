"""The report, built from the made-up runs in ``tests/fixtures/report``."""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml
from defusedxml import ElementTree
from typer.testing import CliRunner

from tryout import config
from tryout.cli import app
from tryout.report import build as report_build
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
from tryout.schema import ProcessMetrics, Usage
from tryout.secrets.redact import scan_tree
from tryout.stats.bootstrap import Paired
from tryout.stats.passk import Interval, TaskScore

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "report"
BOTH = ["made-up-main", "made-up-trial"]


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
        assert "no detectable difference" in row and "ahead" not in row and "[" not in row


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
                cfg["agent"] = "opencode"
        path.write_text(yaml.safe_dump(doc))
    data = build(repo)
    for rows in data.groups.values():
        assert "fake-d" not in rows
    assert [d.id for d in data.excluded.configs] == ["fake-d"]
    assert [(d.id, d.reason) for d in data.excluded.tasks] == [
        ("alpha-9", "made-up: its image no longer builds"),
        ("beta-9", "flaky_f2p"),
    ]
    assert [d.id for d in data.excluded.jobs] == ["made-up-main/alpha-2/fake-b/s2"]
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
        "made-up amendment",
    ):
        assert item in excluded


def test_fresh_table_covers_only_newer_tasks(built: tuple[Path, ReportData]) -> None:
    fresh = built[1].fresh
    assert list(fresh) == ["made-up-model-a"]
    assert fresh["made-up-model-a"]["fake-b"].n_tasks == 4


def test_run_pages_escape_what_an_agent_wrote(built: tuple[Path, ReportData]) -> None:
    page = (built[0] / "report" / "runs" / "made-up-main" / "alpha-1.fake-a.s1.a1.md").read_text()
    assert "<script>" not in page and "@nobody" not in page and "https://example" not in page
    assert "pytest -q \\| tail -1" in page and "exit 1" in page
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
    for path in (repo / "runs").rglob("run.json"):
        edit_json(path, lambda data: data.update(synthetic=False))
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
    import re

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
