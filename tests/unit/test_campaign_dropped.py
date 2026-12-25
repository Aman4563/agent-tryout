"""A task that is dropped in the middle of a campaign never holds it up."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tests.unit import campaign_world as world
from tests.unit import factories
from tests.unit.campaign_world import Scene, recorded, solved
from tryout import config, freeze, store
from tryout.campaign import manifest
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
    written = "".join(p.read_text() for p in (config.REPO_ROOT / "report").rglob("*.md"))
    assert "its image is gone" in written
    assert (f"set aside, as {ASIDE}: 1" in written) is set_aside
    if set_aside:
        assert ASIDE in (its_run().harness_reason or "")
        assert not (store.run_dir(world.CAMPAIGN, ITS_RUN) / "grading.json").exists()


def test_dropped_before_its_run(scene: Scene) -> None:
    first = f"{TASKS[0]}.hosted.s1.a1"
    scene.leaves = {first: and_drop(recorded("fix"))}
    assert scene.run() == "finished"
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


def test_dropped_in_the_middle_of_its_grading(scene: Scene) -> None:
    def dropped_meanwhile(run: RunRecord) -> Grading:
        drop()
        raise RuntimeError("No such image")

    scene.grades = {ITS_RUN: dropped_meanwhile}
    assert scene.run() == "finished"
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


def test_dropped_while_its_run_is_at_work(scene: Scene) -> None:
    scene.leaves = {ITS_RUN: and_drop(recorded("fix"))}
    assert scene.run() == "finished"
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
