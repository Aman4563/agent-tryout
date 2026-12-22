import json
import os
from pathlib import Path

import pytest
from pydantic import BaseModel, field_serializer
from pydantic_core import PydanticSerializationError

from tests.unit import factories as f
from tests.unit.gitutil import commit_all, git
from tryout import config, store


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path)
    return tmp_path


class Exploding(BaseModel):
    value: int = 1

    @field_serializer("value")
    def _boom(self, value: int) -> int:
        raise RuntimeError("serializer failed")


def test_atomic_write_leaves_no_partial_file(tmp_path: Path) -> None:
    target = tmp_path / "out" / "model.json"
    with pytest.raises((RuntimeError, PydanticSerializationError)):
        store.write_json_atomic(target, Exploding())
    assert not target.exists()
    leftovers = list(target.parent.iterdir()) if target.parent.exists() else []
    assert leftovers == []


def test_atomic_write_replaces_existing(tmp_path: Path) -> None:
    target = tmp_path / "v.json"
    target.write_text("old")
    store.write_json_atomic(target, f.validation())
    assert json.loads(target.read_text())["task_id"] == "click-3012"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["v.json"]


def test_task_round_trip(root: Path) -> None:
    task = f.task()
    path = store.write_task(task, "code\r\npatch\n", "test patch\n")
    assert path == root / "tasks" / "click" / "click-3012"
    again, code, test = store.read_task("click-3012")
    assert again == task
    assert code == "code\r\npatch\n"
    assert test == "test patch\n"


def test_validation_round_trip(root: Path) -> None:
    store.write_task(f.task(), "c", "t")
    store.write_validation(f.validation())
    assert store.read_validation("click-3012") == f.validation()


def _frozen_task(root: Path, pr: int = 3012) -> str:
    task = f.task(pr)
    store.write_task(task, "code patch\n", "test patch\n")
    store.write_validation(f.validation(task.id))
    return task.id


def test_task_hash_stable_when_nothing_changes(root: Path) -> None:
    task_id = _frozen_task(root)
    assert store.task_hash(task_id) == store.task_hash(task_id)
    assert len(store.task_hash(task_id)) == 64


def test_task_hash_changes_on_one_byte(root: Path) -> None:
    task_id = _frozen_task(root)
    before = store.task_hash(task_id)
    patch = root / "tasks" / "click" / task_id / "test.patch"
    patch.write_bytes(patch.read_bytes().replace(b"t", b"T", 1))
    assert store.task_hash(task_id) != before


def test_run_id_format() -> None:
    assert (
        store.run_id("click-3012", "claude-sonnet-high", 1, 1)
        == "click-3012.claude-sonnet-high.s1.a1"
    )


def test_run_dir_and_list_runs(root: Path) -> None:
    record = f.run_record()
    folder = store.run_dir("pilot", record.run_id)
    assert folder == root / "runs" / "pilot" / record.run_id
    store.write_json_atomic(folder / "run.json", record)
    assert store.list_runs("pilot") == [record]
    assert store.list_runs("missing") == []


def test_load_campaign(root: Path) -> None:
    campaign = f.campaign()
    (root / "campaigns").mkdir()
    import yaml

    (root / "campaigns" / "pilot.yaml").write_text(yaml.safe_dump(campaign.model_dump(mode="json")))
    assert store.load_campaign("pilot") == campaign


def _frozen_doc(*repos: dict[str, object]) -> dict[str, object]:
    return {"schema_version": 1, "repos": list(repos), "sha256": "x"}


def test_frozen_hash_of_subset_ignores_other_repos() -> None:
    click = {"slug": "click", "quota": 15, "task_ids": ["click-1"], "task_hashes": {"click-1": "h"}}
    hono = {"slug": "hono", "quota": 20, "task_ids": ["hono-2"], "task_hashes": {"hono-2": "g"}}
    only_click = store.frozen_hash_of(_frozen_doc(click), ["click"])
    assert store.frozen_hash_of(_frozen_doc(click, hono), ["click"]) == only_click
    assert store.frozen_hash_of(_frozen_doc(click, hono)) != only_click


def test_verify_frozen_without_file_is_empty(root: Path) -> None:
    assert store.verify_frozen() == []


def test_verify_frozen_detects_changed_task_file(root: Path) -> None:
    first = _frozen_task(root, 3012)
    second = _frozen_task(root, 3013)
    repo = {
        "slug": "click",
        "quota": 15,
        "task_ids": [first, second],
        "task_hashes": {first: store.task_hash(first), second: store.task_hash(second)},
        "shortfall": 13,
    }
    (root / "tasks" / "frozen.json").write_text(json.dumps(_frozen_doc(repo)))
    assert store.verify_frozen() == []
    validation = root / "tasks" / "click" / second / "validation.json"
    validation.write_bytes(validation.read_bytes() + b" ")
    assert store.verify_frozen() == [second]


def _tool_repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q", "-b", "main")
    for rel, text in {
        "src/tryout/a.py": "x = 1\n",
        "campaigns/pilot.yaml": "id: pilot\n",
        "checks/m2.md": "# check\n",
        "uv.lock": "lock\n",
    }.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text)
    commit_all(tmp_path, "base")
    return tmp_path


def test_tool_sha_ignores_bookkeeping_files(tmp_path: Path) -> None:
    root = _tool_repo(tmp_path)
    before = config.tool_sha(root)
    (root / "campaigns" / "pilot.yaml").write_text("id: pilot\nheadline: false\n")
    (root / "checks" / "m2.md").write_text("# check\nmore\n")
    commit_all(root, "bookkeeping")
    assert config.tool_sha(root) == before
    (root / "src" / "tryout" / "a.py").write_text("x = 2\n")
    commit_all(root, "code change")
    assert config.tool_sha(root) != before


def test_tool_inputs_clean(tmp_path: Path) -> None:
    root = _tool_repo(tmp_path)
    assert config.tool_inputs_clean(root)
    (root / "checks" / "m2.md").write_text("dirty bookkeeping\n")
    assert config.tool_inputs_clean(root)
    (root / "src" / "tryout" / "b.py").write_text("y = 1\n")
    assert not config.tool_inputs_clean(root)


def test_cache_layout_under_tryout_cache() -> None:
    assert config.STAGING == config.CACHE / "staging"
    assert config.MIRRORS == config.CACHE / "mirrors"
    assert config.CLI_DIR == config.CACHE / "cli"
    assert config.QUEUE_DIR == config.CACHE / "queue"
    assert config.LOGS == config.CACHE / "logs"
    assert config.BOOTSTRAP_SEED == 4563
    assert os.fspath(config.REPO_ROOT)


@pytest.mark.parametrize("failing", ["replace", "fsync"])
def test_atomic_write_failure_keeps_old_file_and_no_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    target = tmp_path / "v.json"
    target.write_bytes(b"old contents\n")

    def boom(*args: object, **kwargs: object) -> None:
        raise OSError(f"{failing} failed")

    monkeypatch.setattr(store.os, failing, boom)
    with pytest.raises(OSError, match=f"{failing} failed"):
        store.write_bytes_atomic(target, b"new contents\n")
    assert target.read_bytes() == b"old contents\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["v.json"]
