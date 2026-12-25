"""The list of tasks, fixed before the first run: the hash of every task goes into
``tasks/frozen.json``, so that nobody can choose tasks after seeing results. The file is only
ever added to. A task that a fault of ours spoils later is noted in ``tasks/drops.jsonl``."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

from tryout import config, store
from tryout.campaign import clock
from tryout.schema import Strict, Validation


class FreezeError(RuntimeError):
    """Nothing was written. The text says why."""


class FrozenRepo(Strict):
    slug: str
    quota: int
    task_ids: list[str]  # newest merge first
    task_hashes: dict[str, str]
    shortfall: int


# Why a checked task is not taken, in words for one task and for more.
_NOT_VALID = ("did not pass its check", "did not pass their check")
_BY_AI = ("was written with an AI", "were written with an AI")
_TOLD = ("has the fix told in its issue", "have the fix told in their issue")


def _checked(slug: str) -> list[str]:
    """Every task of the repository that was checked, whatever came of it."""
    folder = config.REPO_ROOT / "tasks" / slug
    return sorted(path.parent.name for path in folder.glob("*/validation.json"))


def _why_not(validation: Validation) -> tuple[str, str] | None:
    """Why the task is not taken, or None if it may be."""
    if validation.status != "valid":
        return _NOT_VALID  # a valid one has also passed in an agent's container
    labels = store.read_task(validation.task_id)[0].labels
    if labels.ai_coauthored:
        return _BY_AI
    if labels.solution_in_statement:
        return _TOLD
    return None


def select_tasks(slug: str, quota: int) -> list[str]:
    """The newest merged of the tasks that may be taken, up to ``quota``."""
    found = [
        store.read_task(task_id)[0]
        for task_id in _checked(slug)
        if _why_not(store.read_validation(task_id)) is None
    ]
    found.sort(key=lambda task: (task.merged_at, task.pr), reverse=True)
    return [task.id for task in found[:quota]]


def left_out(slug: str) -> tuple[int, list[str]]:
    """How many tasks were checked, and in words why some of them are not taken."""
    checked = _checked(slug)
    whys = Counter(_why_not(store.read_validation(task_id)) for task_id in checked)
    said = [
        f"{whys[why]} {why[0] if whys[why] == 1 else why[1]}"
        for why in (_NOT_VALID, _BY_AI, _TOLD)
        if whys[why]
    ]
    return len(checked), said


def _path() -> Path:
    return config.REPO_ROOT / "tasks" / "frozen.json"


def _repos() -> list[dict[str, Any]]:
    path = _path()
    if not path.is_file():
        return []
    repos: list[dict[str, Any]] = json.loads(path.read_text(encoding="utf-8"))["repos"]
    return repos


def freeze(slug: str, quota: int) -> FrozenRepo:
    """Add the repository's tasks to the frozen file, in one step."""
    repos = _repos()
    if any(repo["slug"] == slug for repo in repos):
        raise FreezeError(
            f"{slug} is frozen already, and a frozen list is never changed. Nothing was written."
        )
    task_ids = select_tasks(slug, quota)
    if not task_ids:
        raise FreezeError(f"No task of {slug!r} can be taken. Nothing was frozen.")
    frozen = FrozenRepo(
        slug=slug,
        quota=quota,
        task_ids=task_ids,
        task_hashes={task_id: store.task_hash(task_id) for task_id in task_ids},
        shortfall=quota - len(task_ids),
    )
    repos.append(frozen.model_dump())
    document: dict[str, Any] = {"schema_version": 1, "repos": repos}
    document["sha256"] = store.frozen_hash_of(document)
    store.write_bytes_atomic(_path(), (json.dumps(document, indent=2) + "\n").encode())
    return frozen


def frozen_hash(slugs: list[str] | None = None) -> str:
    return store.frozen_hash_of({"repos": _repos()}, slugs)


def _drops() -> Path:
    return config.REPO_ROOT / "tasks" / "drops.jsonl"


def dropped() -> set[str]:
    """The frozen tasks that are left out from now on."""
    path = _drops()
    if not path.is_file():
        return set()
    lines = path.read_text(encoding="utf-8").splitlines()
    return {json.loads(line)["task_id"] for line in lines if line.strip()}


def drop_task(task_id: str, reason: str) -> None:
    """Leave a frozen task out, for a fault of this tool. The frozen file stays as it is."""
    if not reason.strip():
        raise FreezeError("Say what the fault is. Nothing was written.")
    if not any(task_id in repo["task_hashes"] for repo in _repos()):
        raise FreezeError(f"{task_id} is not frozen, so there is nothing to drop.")
    if task_id in dropped():
        raise FreezeError(f"{task_id} is dropped already. Nothing was written.")
    path = _drops()
    old = path.read_text(encoding="utf-8") if path.is_file() else ""
    record = {"task_id": task_id, "reason": reason.strip(), "at": clock.now().isoformat()}
    store.write_bytes_atomic(path, (old + json.dumps(record) + "\n").encode())
