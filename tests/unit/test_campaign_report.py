"""The report reads what a campaign leaves, whatever happened on the way."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from tests.unit import campaign_world as world
from tests.unit import factories
from tests.unit.campaign_world import ANSWERED, ERROR, NO_CONNECTION, Scene, recorded, relay_says
from tests.unit.gitutil import commit_all
from tryout import config
from tryout.cli import app
from tryout.sandbox import docker
from tryout.schema import Grading, RunRecord


@pytest.fixture
def scene(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Scene:
    found = Scene(tmp_path / "root", tmp_path / "cache", monkeypatch.setattr)
    monkeypatch.setattr(docker, "by_label", lambda run_id: [])
    monkeypatch.setattr(docker, "rm_by_label", lambda run_id: [])
    world.build(tmp_path / "root", world.HOSTED_CONFIG, samples=3)
    return found


def unsolved(run: RunRecord) -> Grading:
    update = {
        "run_id": run.run_id, "verdict": "not_solved", "gates": [], "f2p_passed": 0,
        "failure_mode": "incomplete",
    }  # fmt: skip
    return factories.grading().model_copy(update=update)


def name(task: int, sample: int, attempt: int = 1) -> str:
    return f"click-{task}.hosted.s{sample}.a{attempt}"


def report() -> tuple[dict[str, Any], str]:
    """What the command that the runner names at its end writes."""
    result = CliRunner().invoke(app, ["report", "--campaign", world.CAMPAIGN])
    assert result.exit_code == 0, result.output
    folder = config.REPO_ROOT / "report"
    return json.loads((folder / "summary.json").read_text()), (folder / "README.md").read_text()


def test_the_report_counts_every_job_once_and_names_the_rest(scene: Scene) -> None:
    outage = relay_says(ANSWERED, ERROR)
    scene.leaves = {
        name(1, 1): recorded("fix", void_reason="relay_ended: the relay ended before the run did"),
        name(2, 1): outage,
        name(1, 2): recorded("out-of-time"),
        name(2, 2): recorded("allowance"),
    }
    scene.grades = {name(2, 3): unsolved}
    assert scene.run(until=scene.time.now()) == "time"
    # Something changes before the first run, and the owner accepts it.
    world.put(config.REPO_ROOT, "src/tool.py", "VERSION = 2\n")
    commit_all(config.REPO_ROOT, "another version")
    assert scene.run(amend="a fix of the tool") == "finished"
    assert len(scene.names()) == 9 and len(scene.graded) == 6

    data, text = report()
    row = data["groups"]["pooled"]["hosted"]
    assert (row["planned_runs"], row["runs"], row["not_counted"]) == (6, 6, 3)
    assert (row["solved"], row["not_solved"], row["solved_at_limit"]) == (5, 1, {"timeout": 1})
    assert [run["id"] for run in data["excluded"]["given_back"]] == [name(2, 1)]
    assert [each["reason"] for each in data["excluded"]["amendments"]] == ["a fix of the tool"]
    assert "a fix of the tool" in text and not data["made_up"]


def test_a_run_without_an_answer_of_the_model_is_not_counted_and_says_why(scene: Scene) -> None:
    scene.leaves = {name(1, 1, n): relay_says(NO_CONNECTION) for n in (1, 2)}
    assert scene.run() == "finished"
    data, _ = report()
    row = data["groups"]["pooled"]["hosted"]
    assert (row["planned_runs"], row["runs"], row["not_counted"]) == (6, 6, 2)
    page = config.REPO_ROOT / "report" / "runs" / world.CAMPAIGN / f"{name(1, 1)}.md"
    assert "not counted, because" in page.read_text() and "no connection" in page.read_text()


def test_without_a_job_that_never_gets_through_the_report_says_how_much_is_missing(
    scene: Scene,
) -> None:
    """If nothing else is left, a person stops the runner and builds the report, as ``status`` says.
    No command closes such a job, so the report is not a final one."""

    def pressed() -> None:
        raise KeyboardInterrupt

    fails = relay_says(ANSWERED, ERROR, exit=1)
    scene.leaves = {name(1, 1, n): fails for n in range(1, 60)}
    scene.time.later(pressed, hours=20)
    with pytest.raises(KeyboardInterrupt):
        scene.run()
    data, text = report()
    row = data["groups"]["pooled"]["hosted"]
    assert (row["planned_runs"], row["runs"], row["solved"]) == (6, 5, 5)
    assert row["not_counted"] == len(data["excluded"]["given_back"]) > 10
    assert "**Not final.** 5 of 6 planned runs are in" in text


def test_the_report_names_a_job_that_was_given_up(scene: Scene) -> None:
    ours = recorded("fix", void_reason="proxy_not_stopped: it did not answer")
    scene.leaves = {name(1, 1, n): ours for n in range(1, 11)}
    assert [scene.run(resume=True) for _ in range(4)] == ["stopped"] * 3 + ["finished"]
    data, _ = report()
    row = data["groups"]["pooled"]["hosted"]
    assert (row["planned_runs"], row["runs"], row["dropped_runs"]) == (6, 5, 1)
    [job] = data["excluded"]["jobs"]
    assert "10 runs" in job["reason"] and "did not answer" in job["reason"]
