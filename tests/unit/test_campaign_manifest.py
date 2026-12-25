"""What a campaign was begun with is written down before its first run. No change goes unseen."""

from __future__ import annotations

import json
import subprocess
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from tests.unit import campaign_world as world
from tests.unit.gitutil import commit_all
from tryout import config
from tryout.campaign import manifest
from tryout.campaign.setup import Refused, Setup, load
from tryout.sandbox import docker

DAY = date(2026, 12, 26)
ENGINE = {"processors": 8, "memory_bytes": 16_000_000_000}


@pytest.fixture
def ready(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Setup:
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path / "root")
    monkeypatch.setattr(config, "STAGING", tmp_path / "cache" / "staging")
    world.build(tmp_path / "root", world.HOSTED_CONFIG)
    monkeypatch.setattr(manifest, "engine", lambda: dict(ENGINE))
    monkeypatch.setattr(manifest, "image_for", lambda recipe, sha: world.IMAGE)
    return load(world.CAMPAIGN)


def kept() -> dict[str, Any]:
    path = config.REPO_ROOT / "campaigns" / world.CAMPAIGN / "manifest.json"
    found: dict[str, Any] = json.loads(path.read_text())
    return found


def test_the_first_run_writes_down_what_the_campaign_is_made_of(ready: Setup) -> None:
    images = manifest.images(ready)
    first = manifest.keep(ready, images, DAY)
    found = kept()
    assert found["campaign"] == world.CAMPAIGN and found["amendments"] == []
    assert found["tool_sha"] == config.tool_sha()
    assert found["cli"]["opencode"]["version"] == ready.agents["hosted"].adapter.decision().version
    assert found["images"] == dict.fromkeys(world.TASKS, world.IMAGE)
    assert found["engine"] == ENGINE
    assert found["frozen_hash"] == ready.campaign.frozen_hash
    # The same again changes nothing.
    assert manifest.keep(ready, images, DAY) == first and kept() == found


def test_changes_that_are_not_committed_keep_a_campaign_from_starting(ready: Setup) -> None:
    (config.REPO_ROOT / "src" / "new.py").write_text("x = 1\n")
    with pytest.raises(Refused, match="not committed"):
        manifest.keep(ready, manifest.images(ready), DAY)
    assert not (config.REPO_ROOT / "campaigns" / world.CAMPAIGN / "manifest.json").exists()


def test_manifest_drift_refused(ready: Setup) -> None:
    images = manifest.images(ready)
    manifest.keep(ready, images, DAY)
    before = kept()
    # The campaign's own notes are no part of the tool.
    world.put(config.REPO_ROOT, f"campaigns/{world.CAMPAIGN}/days/2026-12-26.md", "a day\n")
    commit_all(config.REPO_ROOT, "a day's notes")
    assert manifest.keep(ready, images, DAY).amendments == []
    world.put(config.REPO_ROOT, "src/tool.py", "VERSION = 2\n")
    commit_all(config.REPO_ROOT, "another version")
    with pytest.raises(Refused, match=r"this tool.*--amend-manifest --reason") as caught:
        manifest.keep(ready, images, DAY)
    assert "images" not in str(caught.value)
    assert kept() == before
    # Accepted with a reason, which the report shows.
    changed = manifest.keep(ready, images, DAY, amend="a wrong word in a message")
    after = kept()
    assert changed.model_dump(mode="json") == after
    assert after["amendments"] == [
        {"day": "2026-12-26", "reason": "a wrong word in a message", "changed": "this tool",
         "old_tool_sha": before["tool_sha"], "new_tool_sha": after["tool_sha"]}
    ]  # fmt: skip
    assert after["tool_sha"] == config.tool_sha() != before["tool_sha"]
    # Written down once, it holds; the same reason given again adds nothing.
    assert manifest.keep(ready, images, DAY, amend="again") == changed


def test_other_limits_in_the_middle_are_another_tool(ready: Setup) -> None:
    """They decide how often a run is made again, and with that which one is the result."""
    images = manifest.images(ready)
    manifest.keep(ready, images, DAY)
    limits = config.REPO_ROOT / "limits.yaml"
    before = limits.read_text()
    limits.write_text(before.replace("max_runs: 10", "max_runs: 3"))
    assert limits.read_text() != before
    with pytest.raises(Refused, match=r"not committed.*limits\.yaml"):
        manifest.keep(ready, images, DAY)
    commit_all(config.REPO_ROOT, "fewer runs")
    with pytest.raises(Refused, match="something else than there is now: this tool"):
        manifest.keep(ready, images, DAY)


@pytest.mark.parametrize(
    ("change", "said"),
    [
        ({"engine": {**ENGINE, "processors": 4}}, "the processors or the memory of Docker"),
        ({"images": {"click-1": "sha256:" + "9" * 64}}, "the images of the tasks"),
        ({"cli": {}}, "the agent's program"),
        ({"configs": []}, "the settings of the agents"),
        ({"campaign_file": "x"}, "the campaign file"),
        ({"frozen_hash": "0" * 64}, "the frozen tasks"),
    ],
)
def test_every_other_part_is_held_to_what_it_was(
    ready: Setup, change: dict[str, Any], said: str
) -> None:
    images = manifest.images(ready)
    manifest.keep(ready, images, DAY)
    path = config.REPO_ROOT / "campaigns" / world.CAMPAIGN / "manifest.json"
    path.write_text(json.dumps({**kept(), **change}))
    with pytest.raises(Refused) as caught:
        manifest.keep(ready, images, DAY)
    assert said in str(caught.value)


def test_an_image_other_than_the_one_the_task_was_checked_in_is_refused(
    ready: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(manifest, "image_for", lambda recipe, sha: "sha256:" + "9" * 64)
    with pytest.raises(Refused, match=r"click-1.*tryout validate --repo click --task click-1`"):
        manifest.images(ready)


def test_docker_is_asked_what_it_has(monkeypatch: pytest.MonkeyPatch) -> None:
    def answer(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        assert args[0] == "info"
        return subprocess.CompletedProcess(args, 0, b"8 16748113920\n", b"")

    monkeypatch.setattr(docker, "run", answer)
    assert manifest.engine() == {"processors": 8, "memory_bytes": 16_748_113_920}
