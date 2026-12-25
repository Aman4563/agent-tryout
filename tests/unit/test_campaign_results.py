"""The results are in ``runs/`` and nowhere else. A start looks whether each of them is there, and
begins nothing if one is not."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from tests.unit import campaign_world as world
from tests.unit.campaign_world import ALL, ERROR, Scene, relay_says
from tests.unit.gitutil import git
from tryout import config, store
from tryout.campaign import loop, manifest, stills
from tryout.campaign.setup import Refused
from tryout.campaign.status import status
from tryout.sandbox import docker


@pytest.fixture
def scene(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Scene:
    found = Scene(tmp_path / "root", tmp_path / "cache", monkeypatch.setattr)
    monkeypatch.setattr(docker, "by_label", lambda run_id: [])
    monkeypatch.setattr(docker, "rm_by_label", lambda run_id: [])
    world.build(tmp_path / "root", world.HOSTED_CONFIG)
    return found


def refused(scene: Scene, **how: bool) -> str:
    """What a start says that begins nothing."""
    made, jobs = scene.names(), scene.jobs()
    with pytest.raises(Refused) as said:
        scene.run(**how)
    assert scene.names() == made and scene.jobs() == jobs
    return str(said.value)


def files(root: Path) -> dict[Path, bytes]:
    return {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}


def test_a_start_in_another_folder_begins_nothing(
    scene: Scene, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The queue is the same for all of them, so it would say that everything is done."""
    home, place = config.REPO_ROOT, tmp_path / "campaign"
    git(home, "worktree", "add", "-q", "-b", "campaign", str(place))
    monkeypatch.setattr(config, "REPO_ROOT", place)
    scene.time.later(lambda: loop.db.halt_lane(connected(), "opencode", "looked at"), minutes=15)
    assert scene.run() == "stopped" and scene.names() == ALL[:2]

    monkeypatch.setattr(config, "REPO_ROOT", home)
    before = files(home)
    said = refused(scene)
    assert "2 finished runs are missing" in said and str(home / "runs" / "small") in said
    assert ALL[0] in said and ALL[1] in said and "Start it there" in said
    # Not even a page or a manifest of a campaign that never ran here.
    assert files(home) == before and manifest.read(world.CAMPAIGN) is None
    assert "2 finished runs are missing" in status(world.CAMPAIGN)
    assert not stills.look(world.CAMPAIGN).running

    monkeypatch.setattr(config, "REPO_ROOT", place)
    assert "missing" not in status(world.CAMPAIGN).splitlines()[0]
    assert scene.run(resume=True) == "finished" and scene.names() == ALL


def connected() -> loop.sqlite3.Connection:
    return loop.db.init_db(config.QUEUE_DIR / f"{world.CAMPAIGN}.sqlite")


@pytest.mark.parametrize("how", [{}, {"enqueue_only": True}, {"resume": True}])
def test_runs_that_were_moved_are_asked_for_and_taken_over_when_they_are_back(
    scene: Scene, tmp_path: Path, how: dict[str, bool]
) -> None:
    assert scene.run() == "finished"
    runs, page = config.REPO_ROOT / "runs", Path("campaigns/small/days/2026-12-24.md")
    text = (config.REPO_ROOT / page).read_text()
    shutil.move(runs, tmp_path / "elsewhere")
    said = refused(scene, **how)
    assert "4 finished runs are missing" in said and "and 1 more" in said and ALL[3] not in said
    # The page is made of the runs, so without them it would lose what it says of them.
    assert (config.REPO_ROOT / page).read_text() == text
    with pytest.raises(Refused, match="missing"):
        loop.grade_campaign(world.CAMPAIGN, say=scene.said.append)
    shutil.move(tmp_path / "elsewhere", runs)
    assert scene.run() == "finished" and scene.names() == ALL


def test_a_run_that_is_lost_for_good_is_made_again_and_no_other(scene: Scene) -> None:
    """The way out that the text names. The day's allowance knows the lost run by its name, and it
    was the job's second one here: the first had its one free try."""
    scene.leaves = {ALL[1]: relay_says(world.ANSWERED, ERROR, exit=1)}
    assert scene.run() == "finished"
    again = ALL[1].replace(".a1", ".a2")
    assert scene.jobs()[again] == "done"
    kept = {run.run_id for run in store.list_runs(world.CAMPAIGN)} - {again}
    shutil.rmtree(store.run_dir(world.CAMPAIGN, again))
    said = refused(scene)
    queue = config.QUEUE_DIR / "small.sqlite"
    assert "1 finished run is missing" in said and again in said and f"Move {queue} away" in said

    queue.rename(queue.with_suffix(".old"))
    made = len(scene.plans)
    assert scene.run() == "finished"
    assert scene.names()[made:] == [ALL[1].replace(".a1", ".a3")]
    assert scene.told(again, "its folder is gone")
    found = {run.run_id for run in store.list_runs(world.CAMPAIGN)}
    assert found == kept | {ALL[1].replace(".a1", ".a3")}
    assert sorted(scene.jobs().values()) == ["done"] * 4


def test_a_folder_without_its_record_is_no_result(scene: Scene) -> None:
    assert scene.run() == "finished"
    (store.run_dir(world.CAMPAIGN, ALL[2]) / "run.json").unlink()
    assert ALL[2] in refused(scene)
