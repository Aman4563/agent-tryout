"""What the owner is told who looks in on a campaign."""

from __future__ import annotations

import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tests.unit import campaign_world as world
from tests.unit.campaign_world import ALL, Scene, recorded
from tests.unit.test_campaign_loop import used
from tryout import config
from tryout.campaign.lock import alone
from tryout.campaign.setup import Refused
from tryout.campaign.status import status
from tryout.sandbox import allowance, docker
from tryout.spike import Plan


@pytest.fixture
def scene(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Scene:
    found = Scene(tmp_path / "root", tmp_path / "cache", monkeypatch.setattr)
    monkeypatch.setattr(docker, "by_label", lambda run_id: [])
    monkeypatch.setattr(docker, "rm_by_label", lambda run_id: [])
    world.build(tmp_path / "root", world.HOSTED_CONFIG)
    return found


def rows() -> list[list[str]]:
    lines = status(world.CAMPAIGN).splitlines()
    head = next(at for at, line in enumerate(lines) if line.startswith("agent "))
    found = []
    for line in lines[head:]:
        if not line:
            break
        found.append([cell.strip() for cell in line.split("  ") if cell.strip()])
    return found


def test_a_campaign_that_has_not_begun(scene: Scene) -> None:
    said = status(world.CAMPAIGN)
    assert "has not begun" in said and "uv run tryout run small" in said


def test_a_campaign_that_was_only_queued(scene: Scene) -> None:
    scene.run(enqueue_only=True)
    assert "0 of 4 jobs have their result" in status(world.CAMPAIGN)
    assert "No runner is at work" in status(world.CAMPAIGN)
    # Two runs fit in a day if each uses all that it may.
    assert rows()[1] == ["opencode", "ready", "0/4", "0", "0", "not known yet, over 2 days"]


def test_a_campaign_that_waits_for_the_next_day(scene: Scene) -> None:
    scene.leaves = dict.fromkeys(ALL, used(750_000, 24_000))
    scene.run(until=datetime(2026, 12, 24, 20, 0, tzinfo=UTC))
    said = status(world.CAMPAIGN)
    assert "2 of 4 jobs have their result" in said
    assert "allowance is used up" in said
    # Each run took ten minutes. What the relay's log counts is little, so days are not the limit.
    assert rows()[1] == ["opencode", "waits", "2/4", "0", "0", "about 20 min of work, over 1 day"]


def test_a_campaign_that_waits_for_a_person(scene: Scene) -> None:
    scene.leaves = {ALL[0]: recorded("refused-key")}
    scene.run()
    said = status(world.CAMPAIGN)
    assert "opencode waits for you" in said and "uv run tryout secrets cloudflare" in said
    assert "Go on with" not in said, "that alone would not help"
    assert rows()[1][:4] == ["opencode", "waits for you", "0/4", "1"]


def test_a_campaign_at_work_and_one_that_was_cut_off(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tryout.campaign import loop

    def cut_off(*args: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(loop, "make", cut_off)
        with pytest.raises(KeyboardInterrupt):
            scene.run()
    assert "goes on" not in scene.said[-1] and "uv run tryout run small" in scene.said[-1]
    assert f"{ALL[0]} was cut off" in status(world.CAMPAIGN)
    with alone(world.CAMPAIGN):
        said = status(world.CAMPAIGN)
        assert "A runner has been at work since" in said
        assert f"Now: click-1, pass 1 of 2, as {ALL[0]}." in said
        assert rows()[1][1] == "at work"
    with alone("another"):
        said = status(world.CAMPAIGN)
        assert "No runner is at work" in said
        # A second runner is refused, so nothing says to start one now.
        assert "uv run tryout run small" not in said and "Campaign another is," in said


def test_a_finished_campaign(scene: Scene) -> None:
    scene.run()
    assert rows()[1] == ["opencode", "finished", "4/4", "0", "0", "nothing"]
    assert "No runner" not in status(world.CAMPAIGN)


def test_no_run_is_named_while_finished_runs_are_missing(scene: Scene) -> None:
    scene.run(until=datetime(2026, 12, 24, 10, 0, tzinfo=UTC))
    shutil.rmtree(config.REPO_ROOT / "runs")
    said = status(world.CAMPAIGN)
    assert "missing" in said and "uv run tryout run" not in said
    with pytest.raises(Refused):
        scene.run()


def test_after_a_refusal_it_says_to_put_that_right_first(scene: Scene) -> None:
    """The command alone would be refused again."""

    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        recorded("fix")(plan, use, staging)
        scene.memory = 8_000_000_000

    scene.leaves = {ALL[0]: left}
    with pytest.raises(Refused):
        scene.run()
    first = "Put that right first"
    assert f"{first}, then go on with `uv run tryout run small`" in status(world.CAMPAIGN)
    assert first in scene.notices[-1] and first in scene.said[-1] + scene.notices[-1]
    # And it is refused.
    with pytest.raises(Refused):
        scene.run()
