"""A task that is dropped in the middle of a campaign never holds it up."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tests.unit import campaign_world as world
from tests.unit import factories
from tests.unit.campaign_world import Scene, recorded, solved
from tests.unit.test_campaign_full_disk import UNSAVED
from tryout import config, freeze, store
from tryout.campaign import manifest, stills
from tryout.campaign.lock import alone
from tryout.campaign.setup import Refused
from tryout.campaign.status import status
from tryout.cli import app
from tryout.sandbox import allowance, docker
from tryout.schema import Grading, RunRecord
from tryout.spike import Plan

TASKS = tuple(f"click-{n}" for n in range(1, 8))
OUT = "click-3"
ITS_RUN = f"{OUT}.hosted.s1.a1"
SAID = f"{OUT} was dropped for a fault of this tool"
ASIDE = "its task was dropped"


@pytest.fixture
def scene(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Scene:
    found = Scene(tmp_path / "root", tmp_path / "cache", monkeypatch.setattr)
    monkeypatch.setattr(docker, "by_label", lambda run_id: [])
    monkeypatch.setattr(docker, "rm_by_label", lambda run_id: [])
    # A commit for each task, so that each has an image of its own.
    made = factories.task
    monkeypatch.setattr(
        factories, "task", lambda pr: made(pr).model_copy(update={"base_sha": str(pr) * 40})
    )
    monkeypatch.setattr(world, "TASKS", TASKS)
    world.build(tmp_path / "root", world.HOSTED_CONFIG, samples=1, task_ids=list(TASKS))
    return found


def drop() -> None:
    freeze.drop_task(OUT, "its image is gone")


def image_is_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    real = manifest.image_for
    monkeypatch.setattr(
        manifest,
        "image_for",
        lambda recipe, sha: "sha256:" + "9" * 64 if sha == "3" * 40 else real(recipe, sha),
    )


def no_image(run: RunRecord) -> Grading:
    raise RuntimeError("No such image")


def and_drop(left: Callable[[Plan, allowance.Use, Path], None]) -> Callable[..., None]:
    def leave(plan: Plan, use: allowance.Use, staging: Path) -> None:
        left(plan, use, staging)
        drop()

    return leave


def page() -> str:
    days = config.REPO_ROOT / "campaigns" / world.CAMPAIGN / "days"
    return sorted(days.glob("*.md"))[-1].read_text()


def its_run() -> RunRecord:
    path = store.run_dir(world.CAMPAIGN, ITS_RUN) / "run.json"
    return RunRecord.model_validate_json(path.read_bytes())


def the_other_six_are_in(scene: Scene, *, set_aside: bool) -> None:
    """Also what status, the report and the page of the day say."""
    done = {name.partition(".")[0] for name, state in scene.jobs().items() if state == "done"}
    assert done == set(TASKS) - {OUT}
    assert len(scene.jobs()) == 6, "nothing of the dropped task waits for anything"
    for run_id in (name for name in scene.jobs()):
        assert (store.run_dir(world.CAMPAIGN, run_id) / "grading.json").is_file()
    assert status(world.CAMPAIGN).count(SAID) == 1
    assert page().count(SAID) == 1
    built = CliRunner().invoke(app, ["report", "--campaign", world.CAMPAIGN, "--out", "report"])
    assert built.exit_code == 0, built.output
    written = (config.REPO_ROOT / "report" / "README.md").read_text()
    assert "its image is gone" in written
    # Nothing of the dropped task is in a number: no rate, no failure, no column of its own.
    assert "6 of 6 planned" in written and "Not final" not in written
    assert "With the dropped tasks' runs" not in written
    assert "| solved | 6 |" in written and "| harness error (not counted) | 0 |" in written
    assert (f"set aside, as {ASIDE}: 1" in written) is set_aside
    if set_aside:
        assert ASIDE in (its_run().harness_reason or "")
        assert not (store.run_dir(world.CAMPAIGN, ITS_RUN) / "grading.json").exists()


@pytest.mark.parametrize("resume", [False, True])
def test_dropped_before_its_run(scene: Scene, resume: bool) -> None:
    first = f"{TASKS[0]}.hosted.s1.a1"
    scene.leaves = {first: and_drop(recorded("fix"))}
    assert scene.run(resume=resume) == "finished"
    assert ITS_RUN not in scene.names()
    the_other_six_are_in(scene, set_aside=False)


@pytest.mark.parametrize("resume", [False, True])
def test_dropped_with_an_ungraded_run_whose_image_is_gone(
    scene: Scene, monkeypatch: pytest.MonkeyPatch, resume: bool
) -> None:
    def cut_off(run: RunRecord) -> Grading:
        raise KeyboardInterrupt

    scene.grades = {ITS_RUN: cut_off}
    with pytest.raises(KeyboardInterrupt):
        scene.run()
    image_is_gone(monkeypatch)
    scene.grades = {ITS_RUN: no_image}
    with pytest.raises(Refused, match="freeze --drop click-3"):
        scene.run(resume=resume)
    drop()
    scene.graded.clear()
    assert scene.run(resume=resume) == "finished"
    assert ITS_RUN not in scene.graded, "not tried again"
    the_other_six_are_in(scene, set_aside=True)


def test_dropped_after_its_grading_had_halted_the_campaign(scene: Scene) -> None:
    scene.grades = {ITS_RUN: no_image}
    assert scene.run() == "stopped"
    assert "--resume" in scene.told("could not be graded")
    drop()
    scene.graded.clear()
    assert scene.run(resume=True) == "finished"
    assert ITS_RUN not in scene.graded
    the_other_six_are_in(scene, set_aside=True)


@pytest.mark.parametrize("resume", [False, True])
def test_dropped_in_the_middle_of_its_grading(scene: Scene, resume: bool) -> None:
    def dropped_meanwhile(run: RunRecord) -> Grading:
        drop()
        raise RuntimeError("No such image")

    scene.grades = {ITS_RUN: dropped_meanwhile}
    assert scene.run(resume=resume) == "finished"
    assert scene.graded.count(ITS_RUN) == 1, "not tried again"
    the_other_six_are_in(scene, set_aside=True)


def test_a_grading_that_was_done_although_the_task_was_dropped_meanwhile_stays(
    scene: Scene,
) -> None:
    def dropped_meanwhile(run: RunRecord) -> Grading:
        drop()
        return solved(run)

    scene.grades = {ITS_RUN: dropped_meanwhile}
    assert scene.run() == "finished"
    assert (store.run_dir(world.CAMPAIGN, ITS_RUN) / "grading.json").is_file()
    assert status(world.CAMPAIGN).count(SAID) == 1


@pytest.mark.parametrize("resume", [False, True])
def test_dropped_while_its_run_is_at_work(scene: Scene, resume: bool) -> None:
    scene.leaves = {ITS_RUN: and_drop(recorded("fix"))}
    assert scene.run(resume=resume) == "finished"
    assert ITS_RUN not in scene.graded
    the_other_six_are_in(scene, set_aside=True)


@pytest.mark.parametrize("left", ["refused-key", "relay"])
def test_nothing_that_its_run_ends_with_halts_the_campaign(scene: Scene, left: str) -> None:
    """Whatever would hold the lane for this run alone: the next run shows if it is general."""
    dies = recorded("fix", void_reason="relay_log_incomplete: the relay did not stop cleanly")
    ends = recorded("refused-key") if left == "refused-key" else dies
    names = [ITS_RUN.replace(".a1", f".a{n}") for n in (1, 2, 3)]
    if left == "relay":
        scene.leaves = {names[0]: dies, names[1]: dies, names[2]: and_drop(dies)}
    else:
        scene.leaves = {ITS_RUN: and_drop(ends)}
    assert scene.run() == "finished"
    assert {name for name, state in scene.jobs().items() if state == "done"} == {
        f"{task}.hosted.s1.a1" for task in TASKS if task != OUT
    }


def test_a_drop_that_is_taken_back(scene: Scene) -> None:
    scene.leaves = {ITS_RUN: and_drop(recorded("fix"))}
    assert scene.run() == "finished"
    (config.REPO_ROOT / "tasks" / "drops.jsonl").unlink()
    began = scene.time.now()
    scene.leaves = {}
    assert scene.run() == "finished"
    again = ITS_RUN.replace(".a1", ".a2")
    assert scene.jobs()[again] == "done" and len(scene.jobs()) == 7
    assert scene.names().count(again) == 1 and len(scene.names()) == 8
    assert (scene.time.now() - began).total_seconds() == 600, "one run, and no pause"
    assert SAID not in status(world.CAMPAIGN)


def test_why_the_campaign_stands_still_stays_the_first_thing_said(scene: Scene) -> None:
    def cut_off(plan: Plan, use: allowance.Use, staging: Path) -> None:
        raise KeyboardInterrupt

    scene.leaves = {ITS_RUN: and_drop(recorded("fix")), f"{TASKS[3]}.hosted.s1.a1": cut_off}
    with pytest.raises(KeyboardInterrupt):
        scene.run()
    with alone(world.CAMPAIGN):
        kept = stills.Stills(world.CAMPAIGN, str, lambda day: None)
        kept.read()
        kept.start()
        kept.begin("Docker does not answer", "Start Docker Desktop.")
        said = status(world.CAMPAIGN)
    assert said.index("Docker does not answer") < said.index(SAID)


@pytest.mark.parametrize("what", ["docker", "network", "disk"])
def test_a_task_that_is_dropped_while_the_runner_waits_gets_no_run(scene: Scene, what: str) -> None:
    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        recorded("fix")(plan, use, staging)
        good = getattr(scene, what)
        gone = 12.0 if what == "disk" else False
        scene.time.later(lambda: setattr(scene, what, gone), minutes=0.5)
        scene.time.later(lambda: freeze.drop_task(TASKS[1], "a fault of ours"), hours=1)
        scene.time.later(lambda: setattr(scene, what, good), hours=2)

    def a_minute(run: RunRecord) -> Grading:
        scene.time.pass_(minutes=1)  # so that it is gone before the next claim
        return solved(run)

    first = f"{TASKS[0]}.hosted.s1.a1"
    scene.leaves, scene.grades = {first: left}, {first: a_minute}
    assert scene.run() == "finished"
    assert not [name for name in scene.names() if name.startswith(f"{TASKS[1]}.")]
    assert len(scene.names()) == 6


def test_the_report_calls_no_lost_run_of_a_dropped_task_unsolved(scene: Scene) -> None:
    full = recorded("fix", void_reason=UNSAVED, disk_full=True)
    names = [ITS_RUN.replace(".a1", f".a{n}") for n in (1, 2, 3)]
    scene.leaves = {names[0]: full, names[1]: full, names[2]: and_drop(full)}
    assert scene.run() == "finished"
    built = CliRunner().invoke(app, ["report", "--campaign", world.CAMPAIGN, "--out", "report"])
    assert built.exit_code == 0, built.output
    written = (config.REPO_ROOT / "report" / "README.md").read_text()
    lost = "runs left out: 3, not counted, as they say nothing about the agent: 3 |"
    assert lost in written
