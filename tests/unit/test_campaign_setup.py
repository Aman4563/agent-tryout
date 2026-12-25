"""What a campaign is checked for before its first run, and what keeps it from starting."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.unit import campaign_world as world
from tests.unit.gitutil import commit_all
from tryout import config
from tryout.campaign import setup
from tryout.campaign.setup import Refused, load
from tryout.secrets import cloudflare
from tryout.secrets.keychain import KeychainError


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path / "root")
    monkeypatch.setattr(config, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(config, "STAGING", tmp_path / "cache" / "staging")
    return tmp_path / "root"


def refusal(root: Path, *configs: dict[str, Any], **changes: Any) -> str:
    world.build(root, *configs, **changes)
    with pytest.raises(Refused) as caught:
        load(world.CAMPAIGN)
    return str(caught.value)


def test_a_campaign_is_read_with_all_that_it_needs(root: Path) -> None:
    world.build(root, world.HOSTED_CONFIG)
    found = load(world.CAMPAIGN)
    assert list(found.tasks) == list(world.TASKS)
    task = found.tasks["click-2"]
    assert (task.spec.pr, task.validation.task_id, task.recipe.slug) == (2, "click-2", "click")
    agent = found.agents["hosted"]
    assert (agent.adapter.name, agent.lane) == ("opencode", "opencode")
    assert found.lanes == {"hosted": "opencode"}
    assert found.campaign.model_pins == {"hosted": agent.cfg.model}


def test_a_campaign_that_is_not_there_is_told_with_those_that_are(root: Path) -> None:
    world.build(root)
    with pytest.raises(Refused, match=r"no campaign named 'other'.*There is: small\."):
        load("other")
    with pytest.raises(Refused, match="no campaign named"):
        load("../small")


def test_a_campaign_file_with_a_mistake_says_which(root: Path) -> None:
    assert "samples" in refusal(root, samples="many")
    assert "names another campaign, 'big'" in refusal(root, id="big")


@pytest.mark.parametrize("name", ["Small", "a b", "a..b", "-a", "a/b"])
def test_a_config_whose_name_cannot_be_part_of_a_runs_is_refused(root: Path, name: str) -> None:
    said = refusal(root, {**world.SCRIPTED_CONFIG, "id": name})
    assert "lower-case letters, digits and dashes" in said


@pytest.mark.parametrize("missing", ["limits", "endpoint"])
def test_a_hosted_model_needs_a_budget_and_the_name_of_its_service(
    root: Path, missing: str
) -> None:
    """The report could not say later what the runs were made with."""
    said = refusal(root, {**world.HOSTED_CONFIG, missing: None})
    assert said.startswith("The config 'hosted' ") and "Nothing was run" in said


def test_a_run_that_never_fits_into_a_day_is_refused(root: Path) -> None:
    budget = {**world.HOSTED_CONFIG["limits"], "budget_input": 2_000_000}  # type: ignore[dict-item]
    assert "more than a whole day" in refusal(root, {**world.HOSTED_CONFIG, "limits": budget})


def test_only_the_model_that_the_allowance_is_counted_for_is_run(root: Path) -> None:
    assert "another model" in refusal(root, {**world.HOSTED_CONFIG, "model": "x"})


def test_an_agent_that_was_not_tried_yet_is_refused(root: Path) -> None:
    world.build(root, world.HOSTED_CONFIG)
    path = root / "spike" / "decisions.json"
    record = json.loads(path.read_text())
    record["agents"]["opencode"]["mode"] = "untested"
    path.write_text(json.dumps(record))
    with pytest.raises(Refused, match=r"has not passed its trial run yet.*docs/live-trial\.md"):
        load(world.CAMPAIGN)


def test_a_task_that_is_not_there_or_not_valid_is_refused(root: Path) -> None:
    assert "click-7" in refusal(root, task_ids=["click-1", "click-7"])
    path = root / "tasks/click/click-1/validation.json"
    valid = json.loads(path.read_text())
    path.write_text(json.dumps({**valid, "status": "dropped", "drop_reason": "flaky_f2p"}))
    with pytest.raises(Refused, match="click-1 is not a valid task") as refused:
        load(world.CAMPAIGN)
    assert "validate it again" not in str(refused.value), "a frozen task is not checked again"


def test_campaign_rejects_wrong_frozen_hash(root: Path) -> None:
    said = refusal(root, world.HOSTED_CONFIG, frozen_hash="0" * 64)
    assert said.startswith("frozen hash mismatch: ")


def test_tasks_that_were_never_frozen_or_not_committed_are_refused(root: Path) -> None:
    said = refusal(root, world.HOSTED_CONFIG, frozen=False)
    assert said.startswith("frozen hash mismatch: ") and "tasks/frozen.json" in said
    # What counts is what is committed, and nobody can have seen this one.
    document = {"repos": [{"slug": "click", "task_ids": [], "task_hashes": {}}]}
    (root / "tasks/frozen.json").write_text(json.dumps(document))
    with pytest.raises(Refused, match="frozen hash mismatch"):
        load(world.CAMPAIGN)


def test_a_task_that_changed_after_it_was_frozen_is_refused(root: Path) -> None:
    world.build(root, world.HOSTED_CONFIG)
    patch = root / "tasks/click/click-2/test.patch"
    patch.write_text("another\n")
    with pytest.raises(Refused, match="frozen task changed: click-2"):
        load(world.CAMPAIGN)
    # Neither does it help to write the new hash down without committing it.
    commit_all(root, "the change alone")
    with pytest.raises(Refused, match="frozen task changed: click-2"):
        load(world.CAMPAIGN)


def test_a_task_that_is_not_among_the_frozen_ones_is_refused(root: Path) -> None:
    world.build(root, world.HOSTED_CONFIG)
    path = root / "tasks/frozen.json"
    document = json.loads(path.read_text())
    del document["repos"][0]["task_hashes"]["click-2"]
    document["repos"][0]["task_ids"] = ["click-1"]
    path.write_text(json.dumps(document))
    commit_all(root, "one task less")
    yaml = root / f"campaigns/{world.CAMPAIGN}.yaml"
    from tryout import store

    old = store.load_campaign(world.CAMPAIGN).frozen_hash
    yaml.write_text(yaml.read_text().replace(old, store.frozen_hash_of(document, ["click"])))
    with pytest.raises(Refused, match="not frozen: click-2"):
        load(world.CAMPAIGN)


def test_a_campaign_of_the_scripted_agent_needs_no_frozen_tasks(root: Path) -> None:
    """Its runs are never reported."""
    world.build(root, frozen=False, frozen_hash="made up")
    assert load(world.CAMPAIGN).agents["scripted"].adapter.synthetic


def test_runs_that_would_have_to_move_to_another_disk_are_refused(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Such a move is no single step, so a crash could leave half a run in its place."""
    disks = {config.STAGING: 1, root / "runs": 2}
    monkeypatch.setattr(setup, "_disk", disks.__getitem__)
    said = refusal(root)
    assert "different disks" in said and "TRYOUT_CACHE" in said
    disks[root / "runs"] = 1
    assert load(world.CAMPAIGN).campaign.id == world.CAMPAIGN


def test_the_key_is_read_only_for_the_agent_that_needs_it(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing() -> cloudflare.Credential:
        raise KeyError(cloudflare.NAME)

    monkeypatch.setattr(cloudflare, "load", missing)
    world.build(root, world.HOSTED_CONFIG)
    with pytest.raises(Refused, match="uv run tryout secrets cloudflare"):
        setup.keys(load(world.CAMPAIGN))
    made_up = cloudflare.Credential(**world.HOSTED)
    monkeypatch.setattr(cloudflare, "load", lambda: made_up)
    found = setup.keys(load(world.CAMPAIGN))
    assert found.hosted == made_up and found.scripted == {}
    assert made_up.api_token.encode() in found.known()
    assert made_up.api_token not in repr(found) and made_up.account_id not in repr(found)


def test_a_stored_key_that_cannot_be_read_is_told_as_well(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken() -> cloudflare.Credential:
        raise KeychainError("cloudflare-workers-ai does not hold both values")

    monkeypatch.setattr(cloudflare, "load", broken)
    world.build(root, world.HOSTED_CONFIG)
    with pytest.raises(Refused, match=r"both values.*uv run tryout secrets cloudflare"):
        setup.keys(load(world.CAMPAIGN))


def test_the_scripted_agent_gets_a_made_up_token(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cloudflare, "load", lambda: pytest.fail("nothing here needs the key"))
    world.build(root)
    first, second = (setup.keys(load(world.CAMPAIGN)) for _ in range(2))
    assert first.scripted != second.scripted
    [token] = first.scripted.values()
    assert token.encode() in first.known() and token not in repr(first)
