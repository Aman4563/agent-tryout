"""A small repository with a campaign in it: two tasks, two passes, and a scripted agent or the
hosted one. Nothing in it is real, and nothing here starts a container."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from tests.unit import factories
from tests.unit.gitutil import commit_all, git
from tests.unit.prs import recipe
from tests.unit.tokens import FAKE_CF_ACCOUNT, fake_cf_token
from tryout import config, store
from tryout.agents.fake import TOKEN_ENV
from tryout.agents.opencode import ENDPOINT, LIMITS, MODEL
from tryout.campaign.setup import Setup
from tryout.schema import Manifest

REPO = Path(__file__).resolve().parents[2]
CAMPAIGN = "small"
TASKS = ("click-1", "click-2")
IMAGE = factories.validation().image_digest
SCRIPTED = {TOKEN_ENV: "made-up-" + "t0ken" * 5}
HOSTED = {"account_id": FAKE_CF_ACCOUNT, "api_token": fake_cf_token()}

SCRIPTED_CONFIG = {
    "id": "scripted", "agent": "fake", "model": "noop", "effort": None, "max_budget_usd": None,
    "max_turns": None, "extra_args": [],
}  # fmt: skip
HOSTED_CONFIG = {
    "id": "hosted", "agent": "opencode", "model": MODEL, "effort": None, "max_budget_usd": None,
    "max_turns": None, "extra_args": [], "limits": LIMITS["small"].model_dump(),
    "endpoint": ENDPOINT,
}  # fmt: skip


def put(root: Path, name: str, data: str | bytes) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.encode() if isinstance(data, str) else data)


def _task(root: Path, task_id: str) -> str:
    """Write one task and return its hash."""
    pr = int(task_id.rpartition("-")[2])
    spec = factories.task(pr)
    valid = factories.validation(task_id).model_copy(update={"tests": ["tests/test_core.py"]})
    folder = f"tasks/click/{task_id}"
    files = {
        "task.json": spec.model_dump_json(indent=2) + "\n",
        "code.patch": "made up\n",
        "test.patch": "made up\n",
        "validation.json": valid.model_dump_json(indent=2) + "\n",
    }
    digest = hashlib.sha256()
    for name in store.TASK_FILES:
        put(root, f"{folder}/{name}", files[name])
        digest.update(name.encode() + b"\0" + files[name].encode() + b"\0")
    return digest.hexdigest()


def build(root: Path, *configs: dict[str, Any], frozen: bool = True, **changes: Any) -> None:
    """Write the repository into ``root`` and commit it. ``changes`` go into the campaign."""
    configs = configs or (SCRIPTED_CONFIG,)
    hashes = {task_id: _task(root, task_id) for task_id in TASKS}
    document = {"repos": [{"slug": "click", "task_ids": list(TASKS), "task_hashes": hashes}]}
    put(root, "limits.yaml", (REPO / "limits.yaml").read_bytes())
    put(root, "recipes/click.yaml", yaml.safe_dump(recipe().model_dump(mode="json")))
    decisions = json.loads((REPO / "spike" / "decisions.json").read_text())
    decisions["agents"]["opencode"]["mode"] = "container"
    put(root, "spike/decisions.json", json.dumps(decisions))
    put(root, "src/tool.py", "VERSION = 1\n")
    if frozen:
        put(root, "tasks/frozen.json", json.dumps(document))
    campaign = {
        "schema_version": 1,
        "id": CAMPAIGN,
        "headline": False,
        "task_ids": list(TASKS),
        "frozen_hash": store.frozen_hash_of(document, ["click"]),
        "configs": list(configs),
        "samples": 2,
        "model_pins": {cfg["id"]: cfg["model"] for cfg in configs if cfg["agent"] != "fake"},
        **changes,
    }
    put(root, f"campaigns/{CAMPAIGN}.yaml", yaml.safe_dump(campaign))
    put(root, ".gitignore", "/runs/\n")
    git(root, "init", "-q", "-b", "main")
    commit_all(root, "made up")


def made_with(setup: Setup) -> Manifest:
    """The manifest that a first start would write, without asking Docker."""
    pins = {}
    for agent in setup.agents.values():
        d = agent.adapter.decision()
        pins[agent.cfg.agent] = {"version": d.version, "sha256": d.artifact.sha256}
    return factories.manifest().model_copy(
        update={
            "campaign": CAMPAIGN,
            "tool_sha": config.tool_sha(),
            "cli": pins,
            "images": dict.fromkeys(TASKS, IMAGE),
        }
    )


class Clock:
    """A clock that moves when it is told to, and when somebody sleeps by it."""

    def __init__(self, start: datetime = datetime(2026, 12, 26, 9, 0, tzinfo=UTC)) -> None:
        self.at = start
        self.slept: list[float] = []

    def now(self) -> datetime:
        return self.at

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.at += timedelta(seconds=seconds)

    def pass_(self, **time: float) -> None:
        self.at += timedelta(**time)
