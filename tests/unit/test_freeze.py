"""Fixing the list of tasks before the first run, and leaving one out later."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tests.unit import factories
from tryout import config, freeze, store
from tryout.agents import opencode
from tryout.campaign import setup
from tryout.cli import app

runner = CliRunner()


@pytest.fixture(autouse=True)
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path)
    return tmp_path


def put(
    pr: int,
    *,
    slug: str = "click",
    day: int = 1,
    status: str = "valid",
    **labels: bool,
) -> str:
    """One checked task, merged ``day`` days into the year."""
    task_id = f"{slug}-{pr}"
    spec = factories.task(pr)
    spec = spec.model_copy(
        update={
            "id": task_id,
            "slug": slug,
            "merged_at": datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=day),
            "labels": spec.labels.model_copy(update=labels),
        }
    )
    checked = factories.validation(task_id).model_copy(
        update={
            "status": status,
            "drop_reason": None if status == "valid" else "no_f2p",
        }
    )
    if status == "valid":
        store.write_task(spec, "code\n", "test\n")
        store.write_validation(checked)
    else:  # of a task that did not pass, only the result is kept
        folder = store.task_dir(task_id)
        folder.mkdir(parents=True)
        (folder / "validation.json").write_text(checked.model_dump_json())
    return task_id


def document(root: Path) -> dict[str, object]:
    found: dict[str, object] = json.loads((root / "tasks" / "frozen.json").read_text())
    return found


def test_select_newest_first_excludes_labels() -> None:
    put(1, day=1)
    put(2, day=9)
    put(3, day=5)
    put(4, day=5)  # merged with 3: the higher number comes first
    put(5, day=20, solution_in_statement=True)
    put(6, day=20, ai_coauthored=True)
    put(7, day=20, status="dropped")
    assert freeze.select_tasks("click", 15) == ["click-2", "click-4", "click-3", "click-1"]
    assert freeze.select_tasks("click", 2) == ["click-2", "click-4"]


def test_shortfall_recorded(root: Path) -> None:
    put(1)
    put(2, day=2)
    assert freeze.freeze("click", 5).shortfall == 3
    [repo] = document(root)["repos"]  # type: ignore[misc]
    assert (repo["slug"], repo["quota"], repo["shortfall"]) == ("click", 5, 3)
    assert repo["task_ids"] == ["click-2", "click-1"]


def test_refreeze_refused(root: Path) -> None:
    put(1)
    freeze.freeze("click", 5)
    before = (root / "tasks" / "frozen.json").read_bytes()
    with pytest.raises(freeze.FreezeError, match="frozen already"):
        freeze.freeze("click", 15)
    assert (root / "tasks" / "frozen.json").read_bytes() == before


def test_a_repository_without_a_task_is_not_frozen(root: Path) -> None:
    """A mistyped name would otherwise be fixed for good, with no task."""
    put(1, status="dropped")
    for slug in ("click", "clik"):
        with pytest.raises(freeze.FreezeError, match="Nothing was frozen"):
            freeze.freeze(slug, 5)
    assert not (root / "tasks" / "frozen.json").exists()


def test_freezing_second_repo_keeps_first_entries_byte_identical(root: Path) -> None:
    put(1)
    put(2, slug="hono")
    freeze.freeze("click", 5)
    path = root / "tasks" / "frozen.json"
    first = path.read_text().split('"repos": [')[1].split("\n  ]")[0].rstrip()
    freeze.freeze("hono", 5)
    assert first in path.read_text()
    assert [repo["slug"] for repo in document(root)["repos"]] == ["click", "hono"]  # type: ignore[index, attr-defined]


def test_freeze_records_task_hashes() -> None:
    put(1)
    put(2)
    frozen = freeze.freeze("click", 5)
    assert frozen.task_hashes == {task_id: store.task_hash(task_id) for task_id in frozen.task_ids}
    assert store.verify_frozen() == []


def test_file_sha256_equals_frozen_hash_of_all_repos(root: Path) -> None:
    put(1)
    put(2, slug="hono")
    freeze.freeze("click", 5)
    freeze.freeze("hono", 5)
    found = document(root)
    assert found["schema_version"] == 1
    assert found["sha256"] == freeze.frozen_hash() == store.frozen_hash_of(found)
    assert freeze.frozen_hash(["click"]) == store.frozen_hash_of(found, ["click"])


def test_a_crash_while_writing_leaves_the_file_as_it_was(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    put(1)
    put(2, slug="hono")
    freeze.freeze("click", 5)
    before = (root / "tasks" / "frozen.json").read_bytes()

    def crash(*args: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(store.os, "replace", crash)
    with pytest.raises(KeyboardInterrupt):
        freeze.freeze("hono", 5)
    assert (root / "tasks" / "frozen.json").read_bytes() == before


def test_a_dropped_task_gets_a_line_and_the_frozen_file_stays(root: Path) -> None:
    put(1)
    put(2)
    freeze.freeze("click", 5)
    before = (root / "tasks" / "frozen.json").read_bytes()
    freeze.drop_task("click-2", "our grader cannot read its report")
    freeze.drop_task("click-1", "another fault")
    lines = (root / "tasks" / "drops.jsonl").read_text().splitlines()
    first = json.loads(lines[0])
    assert (first["task_id"], first["reason"]) == ("click-2", "our grader cannot read its report")
    assert datetime.fromisoformat(first["at"]).tzinfo is not None
    assert len(lines) == 2 and freeze.dropped() == {"click-1", "click-2"}
    assert (root / "tasks" / "frozen.json").read_bytes() == before


def test_only_a_frozen_task_is_dropped_and_only_once() -> None:
    put(1)
    put(2)
    freeze.freeze("click", 1)
    for task_id, why in (("click-1", "not frozen"), ("click-9", "not frozen")):
        with pytest.raises(freeze.FreezeError, match=why):
            freeze.drop_task(task_id, "a fault")
    with pytest.raises(freeze.FreezeError, match="what the fault is"):
        freeze.drop_task("click-2", "  ")
    freeze.drop_task("click-2", "a fault")
    with pytest.raises(freeze.FreezeError, match="dropped already"):
        freeze.drop_task("click-2", "a fault")


def test_the_command_says_what_it_froze_and_what_is_missing() -> None:
    put(1)
    put(2, status="dropped")
    put(3, solution_in_statement=True)
    result = runner.invoke(app, ["freeze", "--repo", "click", "--quota", "3"])
    assert result.exit_code == 0, result.output
    assert "1 task of click is frozen: click-1." in result.output
    assert "2 are missing to the quota of 3." in result.output
    assert "1 did not pass its check" in result.output
    assert "1 has the fix told in its issue" in result.output
    assert f"sha256 {freeze.frozen_hash()}" in result.output
    again = runner.invoke(app, ["freeze", "--repo", "click", "--quota", "3"])
    assert again.exit_code == 2 and "frozen already" in again.output


def test_the_command_drops_only_with_a_fault_of_ours(root: Path) -> None:
    put(1)
    freeze.freeze("click", 1)
    without = runner.invoke(app, ["freeze", "--drop", "click-1"])
    assert without.exit_code == 2 and "--harness-fault" in without.output
    assert not (root / "tasks" / "drops.jsonl").exists()
    result = runner.invoke(app, ["freeze", "--drop", "click-1", "--harness-fault", "a fault"])
    assert result.exit_code == 0, result.output
    assert freeze.dropped() == {"click-1"}


@pytest.mark.parametrize(
    "args",
    [[], ["--repo", "click"], ["--quota", "3"], ["--drop", "click-1", "--repo", "click"]],
)
def test_the_command_refuses_half_an_order(root: Path, args: list[str]) -> None:
    put(1)
    assert runner.invoke(app, ["freeze", *args]).exit_code == 2
    assert not (root / "tasks" / "frozen.json").exists()


def test_the_first_campaign_loads_once_the_agent_has_passed_its_trial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All that `run` checks before it needs Docker or the key, on the committed files."""
    monkeypatch.setattr(config, "REPO_ROOT", Path(__file__).resolve().parents[2])
    monkeypatch.setattr(config, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(config, "STAGING", tmp_path / "cache" / "staging")
    monkeypatch.setattr(setup, "_check_places", lambda: None)
    monkeypatch.setattr(setup, "runnable", lambda decision: True)
    found = setup.load("click-1")
    [agent] = found.agents.values()
    assert agent.cfg.limits == opencode.LIMITS["small"] and found.campaign.samples == 3
    [repo] = document(config.REPO_ROOT)["repos"]  # type: ignore[misc]
    assert sorted(found.tasks) == sorted(repo["task_ids"])
