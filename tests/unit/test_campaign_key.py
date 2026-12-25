"""A run that held a key stops the campaign until a person has looked, wherever in it the run is."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from tests.unit import campaign_world as world
from tests.unit.campaign_world import Scene, recorded, solved
from tryout import freeze
from tryout.campaign.doctor import next_step
from tryout.campaign.status import status
from tryout.sandbox import allowance, docker
from tryout.schema import GateHit, Grading, RunRecord
from tryout.spike import Plan

TASKS = ("click-1", "click-2", "click-3")
MIDDLE, LAST = "click-2", "click-3"
FOUND = "in what a run left, there was a key"
HOLD = "before somebody knows how it got there"


def scene_of(tasks: tuple[str, ...], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Scene:
    found = Scene(tmp_path / "root", tmp_path / "cache", monkeypatch.setattr)
    monkeypatch.setattr(docker, "by_label", lambda run_id: [])
    monkeypatch.setattr(docker, "rm_by_label", lambda run_id: [])
    monkeypatch.setattr(world, "TASKS", tasks)
    world.build(tmp_path / "root", world.HOSTED_CONFIG, samples=1, task_ids=list(tasks))
    return found


@pytest.fixture
def scene(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Scene:
    return scene_of(TASKS, tmp_path, monkeypatch)


def holds_a_key(then: Callable[[], None]) -> Callable[[Plan, allowance.Use, Path], None]:
    hidden = "".join(f"\\u{ord(letter):04x}" for letter in world.HOSTED["api_token"])

    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        recorded("fix")(plan, use, staging)
        path = staging / "exports" / "0.out"
        path.write_text(path.read_text().replace("The sum looks wrong", hidden))
        then()

    return left


def graded_with_a_key(then: Callable[[], None]) -> Callable[[RunRecord], Grading]:
    def grading(run: RunRecord) -> Grading:
        then()
        hits = [GateHit(gate="web_use", evidence=world.HOSTED["api_token"])]
        update = {"verdict": "not_solved", "gates": hits, "failure_mode": "gate_fail"}
        return solved(run).model_copy(update=update)

    return grading


def a_key_in(scene: Scene, where: str, task: str, dropped: bool) -> str:
    """Put one there, and return the name of the run that holds it."""
    name = f"{task}.hosted.s1.a1"

    def then() -> None:
        if dropped:
            freeze.drop_task(task, "a fault of ours")

    if where == "run":
        scene.leaves = {name: holds_a_key(then)}
    else:
        scene.grades = {name: graded_with_a_key(then)}
    return name


def page() -> str:
    days = world.config.REPO_ROOT / "campaigns" / world.CAMPAIGN / "days"
    return sorted(days.glob("*.md"))[-1].read_text()


def stands_for_a_person(scene: Scene) -> None:
    notice = scene.notices[-1]
    for said in (notice, status(world.CAMPAIGN), next_step(world.CAMPAIGN)):
        assert FOUND in said.lower() and HOLD in said
    assert "Finished" not in scene.said[-1] + notice
    assert "waits for a person: a key was found" in page()
    row = [line for line in status(world.CAMPAIGN).splitlines() if line.startswith("opencode ")]
    assert "waits for you" in row[0]


@pytest.mark.parametrize("dropped", [False, True], ids=["kept", "dropped"])
@pytest.mark.parametrize("task", [MIDDLE, LAST], ids=["in-the-middle", "the-last-run"])
@pytest.mark.parametrize("where", ["run", "grading"])
def test_a_key_stops_the_campaign(scene: Scene, where: str, task: str, dropped: bool) -> None:
    name = a_key_in(scene, where, task, dropped)
    assert scene.run() == "stopped"
    assert scene.names()[-1] == name, "no run after it"
    stands_for_a_person(scene)
    assert scene.run() == "stopped", "not without a person"
    scene.leaves, scene.grades = {}, {}
    assert scene.run(resume=True) == "finished"
    assert FOUND not in status(world.CAMPAIGN).lower()
    assert "is finished" in next_step(world.CAMPAIGN)


@pytest.mark.parametrize("where", ["run", "grading"])
def test_a_key_in_a_campaign_of_which_no_job_is_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    scene = scene_of((LAST,), tmp_path, monkeypatch)
    a_key_in(scene, where, LAST, dropped=True)
    assert scene.run() == "stopped"
    said = (scene.notices[-1], status(world.CAMPAIGN), next_step(world.CAMPAIGN))
    assert all(HOLD in each for each in said)
    assert scene.run(resume=True) == "finished"
