"""A task that was dropped in the middle of a campaign is not run any more."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from tests.unit import campaign_world as world
from tests.unit.campaign_world import Scene
from tryout import freeze
from tryout.sandbox import docker


@pytest.fixture
def scene(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Scene:
    found = Scene(tmp_path / "root", tmp_path / "cache", monkeypatch.setattr)
    monkeypatch.setattr(docker, "by_label", lambda run_id: [])
    monkeypatch.setattr(docker, "rm_by_label", lambda run_id: [])
    world.build(tmp_path / "root", world.HOSTED_CONFIG)
    return found


def test_the_jobs_of_a_dropped_task_are_left_out(scene: Scene) -> None:
    until = datetime(2026, 12, 24, 9, 45, tzinfo=UTC)  # time for one run only
    assert scene.run(until=until) == "time"
    [first] = scene.names()
    other = "click-2" if first.startswith("click-1.") else "click-1"
    freeze.drop_task(other, "a fault of ours")
    assert scene.run() == "finished", scene.said
    assert all(not name.startswith(f"{other}.") for name in scene.names())
    assert len(scene.names()) == 2  # both passes of the task that stays
    scene.told("not run", "tasks/drops.jsonl")


def test_a_campaign_whose_tasks_are_all_dropped_is_finished(scene: Scene) -> None:
    for task_id in world.TASKS:
        freeze.drop_task(task_id, "a fault of ours")
    assert scene.run() == "finished", scene.said
    assert scene.names() == []


def test_a_dropped_task_is_not_queued_again_by_a_later_start(scene: Scene) -> None:
    freeze.drop_task("click-2", "a fault of ours")
    scene.run(enqueue_only=True)
    assert scene.jobs() == {"click-1 1": "queued", "click-1 2": "queued"}
    assert scene.told("enqueued") == "enqueued 2"
