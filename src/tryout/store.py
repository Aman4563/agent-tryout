"""The on-disk task and run store, all paths relative to ``config.REPO_ROOT``."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel

from tryout import config
from tryout.schema import Campaign, RunRecord, TaskSpec, Validation

TASK_FILES = ("task.json", "code.patch", "test.patch", "validation.json")


def write_bytes_atomic(path: Path, data: bytes) -> None:
    """Write ``data`` to a temp file next to ``path``, then ``os.replace`` it into place."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


def write_json_atomic(path: Path, model: BaseModel) -> None:
    # Serialize first: a failing serializer never creates a file.
    data = model.model_dump_json(indent=2).encode("utf-8") + b"\n"
    write_bytes_atomic(path, data)


def _slug_of(task_id: str) -> str:
    slug, sep, pr = task_id.rpartition("-")
    if not sep or not slug or not pr.isdigit():
        raise ValueError(f"not a task id: {task_id!r}")
    return slug


def task_dir(task_id: str) -> Path:
    return config.REPO_ROOT / "tasks" / _slug_of(task_id) / task_id


def write_task(task: TaskSpec, code_patch: str, test_patch: str) -> Path:
    """Write the task's files. A validation of other files than these is removed."""
    refuse_frozen(task.id)
    folder = config.REPO_ROOT / "tasks" / task.slug / task.id
    files = {
        "task.json": task.model_dump_json(indent=2).encode("utf-8") + b"\n",
        "code.patch": code_patch.encode("utf-8"),
        "test.patch": test_patch.encode("utf-8"),
    }
    paths = {folder / name: data for name, data in files.items()}
    if not all(path.is_file() and path.read_bytes() == data for path, data in paths.items()):
        (folder / "validation.json").unlink(missing_ok=True)
    for path, data in paths.items():
        write_bytes_atomic(path, data)
    return folder


def read_task(task_id: str) -> tuple[TaskSpec, str, str]:
    folder = task_dir(task_id)
    task = TaskSpec.model_validate_json((folder / "task.json").read_bytes())
    code = (folder / "code.patch").read_bytes().decode("utf-8")
    test = (folder / "test.patch").read_bytes().decode("utf-8")
    return task, code, test


def update_task(task: TaskSpec) -> None:
    """Rewrite ``task.json`` alone, with what validation found out; the validation stays."""
    refuse_frozen(task.id)
    write_json_atomic(task_dir(task.id) / "task.json", task)


class FrozenTaskError(RuntimeError):
    """The task's files are frozen: results already rest on them."""


def refuse_frozen(task_id: str) -> None:
    path = config.REPO_ROOT / "tasks" / "frozen.json"
    if path.is_file():
        repos = json.loads(path.read_text(encoding="utf-8"))["repos"]
        if any(task_id in (*r.get("task_ids", ()), *r["task_hashes"]) for r in repos):
            raise FrozenTaskError(f"{task_id} is frozen and cannot be changed")


def write_validation(v: Validation) -> None:
    refuse_frozen(v.task_id)
    write_json_atomic(task_dir(v.task_id) / "validation.json", v)


def write_timing(task_id: str, suite_seconds: float) -> None:
    """The slowest run's seconds, beside the hashed files: they differ from run to run."""
    data = json.dumps({"suite_seconds": round(suite_seconds, 1)}).encode() + b"\n"
    write_bytes_atomic(task_dir(task_id) / "timing.json", data)


def read_validation(task_id: str) -> Validation:
    return Validation.model_validate_json((task_dir(task_id) / "validation.json").read_bytes())


def task_hash(task_id: str) -> str:
    """sha256 over ``name\\0bytes\\0`` of the four task files, in a fixed order."""
    folder = task_dir(task_id)
    digest = hashlib.sha256()
    for name in TASK_FILES:
        digest.update(name.encode() + b"\0" + (folder / name).read_bytes() + b"\0")
    return digest.hexdigest()


def run_id(task_id: str, config_id: str, sample: int, attempt: int) -> str:
    return f"{task_id}.{config_id}.s{sample}.a{attempt}"


def run_dir(campaign: str, run_id: str) -> Path:
    return config.REPO_ROOT / "runs" / campaign / run_id


def list_runs(campaign: str) -> list[RunRecord]:
    folder = config.REPO_ROOT / "runs" / campaign
    if not folder.is_dir():
        return []
    return [
        RunRecord.model_validate_json(path.read_bytes())
        for path in sorted(folder.glob("*/run.json"))
    ]


def load_campaign(campaign_id: str) -> Campaign:
    path = config.REPO_ROOT / "campaigns" / f"{campaign_id}.yaml"
    return Campaign.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def frozen_hash_of(frozen_doc: dict[str, Any], slugs: list[str] | None = None) -> str:
    repos = [r for r in frozen_doc["repos"] if slugs is None or r["slug"] in slugs]
    canonical = json.dumps(repos, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def verify_frozen(frozen_doc: dict[str, Any] | None = None) -> list[str]:
    """IDs of frozen tasks whose files no longer hash to the recorded value."""
    if frozen_doc is None:
        path = config.REPO_ROOT / "tasks" / "frozen.json"
        if not path.is_file():
            return []
        frozen_doc = json.loads(path.read_text(encoding="utf-8"))
    changed: list[str] = []
    for repo in frozen_doc["repos"]:
        recorded: dict[str, str] = repo["task_hashes"]
        for task_id in repo.get("task_ids", list(recorded)):
            try:
                actual = task_hash(task_id)
            except FileNotFoundError:
                actual = None
            if actual != recorded.get(task_id):
                changed.append(task_id)
    return changed
