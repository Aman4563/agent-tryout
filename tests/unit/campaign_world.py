"""A small repository with a campaign in it: two tasks, two passes, and a scripted agent or the
hosted one. Nothing in it is real, and nothing here starts a container."""

from __future__ import annotations

import builtins
import errno
import hashlib
import io
import json
import math
import os
import shutil
import signal
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NoReturn

import pytest
import yaml

from tests.e2e.scenarios import FIXTURES
from tests.unit import factories
from tests.unit.gitutil import commit_all, git
from tests.unit.prs import recipe
from tests.unit.tokens import FAKE_CF_ACCOUNT, fake_cf_token
from tryout import config, store
from tryout.agents.fake import TOKEN_ENV
from tryout.agents.opencode import ENDPOINT, LIMITS, MODEL
from tryout.campaign import clock, grading, loop, machine, manifest, run
from tryout.campaign.setup import Setup
from tryout.env.recipe import Recipe
from tryout.queue import db
from tryout.sandbox import allowance, docker, leftovers
from tryout.sandbox.relay import read_relay_log
from tryout.schema import Grading, Manifest, RunRecord
from tryout.secrets import cloudflare
from tryout.spike import Plan, SpikeError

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
    hashes = {task_id: _task(root, task_id) for task_id in TASKS}
    changes = {"samples": 2, **changes}
    configs = configs or (SCRIPTED_CONFIG,)
    around(root, recipe(), hashes, *configs, name=CAMPAIGN, frozen=frozen, **changes)


def around(
    root: Path,
    recipe: Recipe,
    hashes: dict[str, str],
    *configs: dict[str, Any],
    name: str,
    frozen: bool = True,
    limits: dict[str, Any] | None = None,
    **changes: Any,
) -> None:
    """Write what the campaign ``name`` on these tasks needs beside them, and commit it all.
    ``limits`` go into limits.yaml."""
    slug, tasks = recipe.slug, list(hashes)
    document = {"repos": [{"slug": slug, "task_ids": tasks, "task_hashes": hashes}]}
    all_limits = {**yaml.safe_load((REPO / "limits.yaml").read_text()), **(limits or {})}
    put(root, "limits.yaml", yaml.safe_dump(all_limits))
    put(root, f"recipes/{slug}.yaml", yaml.safe_dump(recipe.model_dump(mode="json")))
    decisions = json.loads((REPO / "spike" / "decisions.json").read_text())
    decisions["agents"]["opencode"]["mode"] = "container"
    put(root, "spike/decisions.json", json.dumps(decisions))
    put(root, "src/tool.py", "VERSION = 1\n")
    if frozen:
        put(root, "tasks/frozen.json", json.dumps(document))
    campaign = {
        "schema_version": 1,
        "id": name,
        "headline": False,
        "task_ids": tasks,
        "frozen_hash": store.frozen_hash_of(document, [slug]),
        "configs": list(configs),
        "model_pins": {cfg["id"]: cfg["model"] for cfg in configs if cfg["agent"] != "fake"},
        **changes,
    }
    put(root, f"campaigns/{name}.yaml", yaml.safe_dump(campaign))
    put(root, ".gitignore", "/runs/\n")
    git(root, "init", "-q", "-b", "main")
    commit_all(root, "made up")


Left = Callable[[Plan, allowance.Use, Path], None]  # puts into staging what a sandbox leaves


def recorded(name: str, **meta: Any) -> Left:
    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        use.tokens = (30_444, 72)
        shutil.copytree(FIXTURES / name, staging, dirs_exist_ok=True)
        (staging / "expected.trajectory.jsonl").unlink()
        path = staging / "meta.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), **meta}))

    return left


# One request each, as the relay logs it. A request is about 30,000 bytes, and is reckoned with a
# token for each of them where the service gives no count.
ANSWERED = {"outcome": "answered", "status": 200, "upstream_status": 200, "counts": "provider",
            "input_tokens": 7_424, "output_tokens": 16}  # fmt: skip
NO_CONNECTION = {"outcome": "failed", "reason": "no-connection", "status": 502}
ERROR = {"outcome": "failed", "reason": "provider-error", "status": 502, "upstream_status": 500,
         "counts": "estimate", "input_tokens": 30_720}  # fmt: skip
SILENT = {"outcome": "failed", "reason": "too-slow", "status": 502, "counts": "estimate",
          "input_tokens": 30_720, "output_tokens": 8_192}  # fmt: skip
BROKEN = {**SILENT, "reason": "broken-reply", "status": 200, "upstream_status": 200,
          "reply_bytes": 900}  # fmt: skip
STOPPED = {**SILENT, "outcome": "stopped", "reason": "", "status": 0}
NO_ROOM = {"outcome": "rate", "status": 403, "upstream_status": 429}
NO_BUDGET = {"outcome": "budget", "status": 402, "tries": 0}
NOT_TAKEN = {"outcome": "refused", "reason": "not-json", "status": 400, "tries": 0}


def rejected(status: int) -> dict[str, Any]:
    return {"outcome": "rejected", "status": 400, "upstream_status": status}


def relay_says(*entries: dict[str, Any], by_itself: bool = False, **meta: Any) -> Left:
    """A run whose relay has this log, and that is settled by it. The logs are made up: no
    recording shows a service that is down from the first request on."""

    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        recorded("fix", **meta)(plan, use, staging)
        end = {"event": "end", "logged": len(entries), "unlogged": 0, "by_itself": by_itself}
        lines = [{"ts": clock.now().isoformat(), "tries": 1, **entry} for entry in entries]
        text = "".join(json.dumps(line) + "\n" for line in [*lines, end])
        (staging / "relay.jsonl").write_text(text)
        use.tokens = read_relay_log(text).used

    return left


def scripted(*events: dict[str, Any], exit_: int = 0) -> Left:
    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        recorded("fix", exit=exit_, relay=None)(plan, use, staging)
        (staging / "relay.jsonl").unlink()
        lines = [{"t": 0.0, "type": "system", "subtype": "init", "model": "made-up"}, *events]
        (staging / "native.ndjson").write_text("".join(json.dumps(line) + "\n" for line in lines))

    return left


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
    """A clock that moves when it is told to, and when somebody sleeps by it. It starts on the day
    that the recordings are from."""

    def __init__(self, start: datetime = datetime(2026, 12, 24, 9, 0, tzinfo=UTC)) -> None:
        self.at = start
        self.slept: list[float] = []
        self.lid_closed = timedelta()
        self.meanwhile: Callable[[], object] = lambda: None  # done whenever something happens
        self._later: list[tuple[datetime, Callable[[], None]]] = []

    def now(self) -> datetime:
        return self.at

    def awake(self) -> float:
        """The clock that stands still while the computer sleeps."""
        return (self.at - self.lid_closed).timestamp()

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.pass_(seconds=seconds)

    def pass_(self, **time: float) -> None:
        self.at += timedelta(**time)
        while self._later and self._later[0][0] <= self.at:
            self._later.pop(0)[1]()
            self.meanwhile()
        self.meanwhile()

    def close_lid(self, **time: float) -> None:
        """The computer sleeps for this long."""
        self.lid_closed += timedelta(**time)
        self.pass_(**time)

    def later(self, do: Callable[[], None], **time: float) -> None:
        """Something that happens by itself, this long from now."""
        self._later.append((self.at + timedelta(**time), do))
        self._later.sort(key=lambda planned: planned[0])


ALL = [f"{task}.hosted.s{n}.a1" for n in (1, 2) for task in TASKS]  # the runs, if all goes well


class Scene:
    """The campaign ``small`` with all that is outside of the runner played: the sandbox, the
    grader, Docker, the network, the disk, the key and the time. Each run takes ``minutes``, and
    leaves what ``service`` says for its time, or ``leaves`` for its name, or the recording of a run
    that went well."""

    def __init__(
        self,
        root: Path,
        cache: Path,
        patch: Callable[[Any, str, Any], None] = setattr,
        start: datetime | None = None,
    ) -> None:
        self.time = Clock(start) if start else Clock()
        self.minutes = 10  # that each run takes
        self.leaves: dict[str, Left] = {}
        self.service: Callable[[], Left | None] = lambda: None  # what it does to every run now
        self.grades: dict[str, Callable[[RunRecord], Grading]] = {}
        self.plans: list[Plan] = []
        self.sandboxed = False  # whether a sandbox is at work at this moment
        self.graded: list[str] = []
        self.said: list[str] = []
        self.notices: list[str] = []
        self.heard: list[datetime] = []  # when each of them was given
        self.docker = self.network = True
        self.containers = False  # whether a run makes something in Docker, and removes it
        self.disk = 90.0
        self.memory = 16_000_000_000

        time = self.time

        class Now(datetime):
            @classmethod
            def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
                return time.now()

        for name, path in (
            ("REPO_ROOT", root), ("CACHE", cache), ("STAGING", cache / "staging"),
            ("LOGS", cache / "logs"), ("QUEUE_DIR", cache / "queue"),
        ):  # fmt: skip
            patch(config, name, path)
        patch(clock, "now", time.now)
        patch(clock, "sleep", time.sleep)
        patch(clock, "awake", time.awake)
        patch(allowance, "datetime", Now)
        patch(cloudflare, "load", lambda: cloudflare.Credential(**HOSTED))
        patch(run, "run_once", self._run_once)
        patch(grading, "grade", self._grade)
        patch(manifest, "image_for", lambda recipe, sha: IMAGE)
        patch(manifest, "engine", lambda: {"processors": 8, "memory_bytes": self.memory})
        patch(machine, "docker_answers", lambda: self.docker)
        patch(machine, "network_answers", lambda: self.network)
        patch(machine, "disk_free_gb", lambda: self.disk)
        patch(machine, "disk_watched", nullcontext)
        patch(machine, "_last_full", -math.inf)
        self.time.meanwhile = lambda: machine.disk_is_full()
        patch(machine, "notify", self._notify)
        patch(machine, "kept_awake", nullcontext)
        # A quarter of the time that these tests take. No power fails here.
        patch(os, "sync", lambda: None)

    def gone(self, what: str, after: timedelta, how_long: timedelta) -> None:
        """Docker or the network is gone in this time from now."""
        begin, end = after.total_seconds(), (after + how_long).total_seconds()
        self.time.later(lambda: setattr(self, what, False), seconds=begin)
        self.time.later(lambda: setattr(self, what, True), seconds=end)

    def _notify(self, text: str) -> None:
        self.notices.append(text)
        self.heard.append(self.time.now())

    def _run_once(self, plan: Plan, use: allowance.Use) -> Path:
        staging = config.STAGING / plan.run_id
        staging.mkdir(parents=True)
        self.plans.append(plan)
        self.sandboxed = True
        try:
            return self._sandbox(plan, use, staging)
        finally:
            self.sandboxed = False

    def _sandbox(self, plan: Plan, use: allowance.Use, staging: Path) -> Path:
        if self.containers:
            docker.volume_create(f"ws-{plan.run_id}", labels={"tryout.run": plan.run_id})
        use.unknown()
        left = self.service() or self.leaves.get(plan.run_id, recorded("fix"))
        self.time.pass_(minutes=self.minutes)
        try:
            left(plan, use, staging)
        except SpikeError:
            shutil.rmtree(staging)
            raise
        except OSError as error:
            if error.errno not in (errno.ENOSPC, errno.EDQUOT):
                raise
            shutil.rmtree(staging)
            raise SpikeError("no room") from error
        if self.containers:
            assert docker.rm_by_label(plan.run_id) == []
            leftovers.forget(plan.run_id)
        return staging

    def _grade(self, task: Any, v: Any, recipe: Any, image: str, folder: Path, *rest: Any) -> Any:
        self.graded.append(folder.name)
        record = RunRecord.model_validate_json((folder / "run.json").read_bytes())
        return self.grades.get(folder.name, solved)(record)

    def run(self, **how: Any) -> str | None:
        with with_an_end():
            return loop.run_campaign(CAMPAIGN, say=self.said.append, **how)

    def names(self) -> list[str]:
        """The runs that were made, in their order."""
        return [plan.run_id for plan in self.plans]

    def jobs(self) -> dict[str, str]:
        """The state of every job, by the name of its last run."""
        conn = db.init_db(config.QUEUE_DIR / f"{CAMPAIGN}.sqlite")
        try:
            rows = conn.execute("SELECT * FROM jobs").fetchall()
            return {row["run_id"] or f"{row['task_id']} {row['sample']}": row["state"]
                    for row in rows}  # fmt: skip
        finally:
            conn.close()

    def told(self, *words: str) -> str:
        """The one thing said that has all of these words in it."""
        found = [text for text in self.said if all(word in text for word in words)]
        assert len(found) == 1, (words, self.said)
        return found[0]


class FullDisk:
    """The disk of a scene as a real one that has not a byte left, whenever ``scene.disk`` is 0. No
    file, folder or name is added then, and a queue opens only if somebody has it open already. What
    a file holds can still be written over, and removed. So it was on a disk of 60 MB with APFS.

    ``writes`` names all that was added, in the order in which it came, and whether a sandbox did
    it. ``fills`` is asked before each of them whether the disk is full from this one on. It is so
    once, for an hour."""

    def __init__(self, scene: Scene, patch: Callable[[Any, str, Any], None] = setattr) -> None:
        self.scene = scene
        self.writes: list[str] = []
        self.refused: list[str] = []  # all that it had no room for
        self.fills: Callable[[str], bool] | None = None

        for name in ("mkdir", "rename", "replace"):
            patch(os, name, self._adds(name, getattr(os, name)))
        opened, file, queue, writing = os.open, builtins.open, db.init_db, db._writing

        def os_open(path: Any, flags: int, *args: Any, **more: Any) -> int:
            if flags & os.O_CREAT and not os.path.exists(path):
                self._add("open", path)
            return opened(path, flags, *args, **more)

        def open_(path: Any, mode: str = "r", *args: Any, **more: Any) -> Any:
            # An empty file that stays empty is only a lock.
            empty = "w" in mode and os.path.isfile(path) and not os.path.getsize(path)
            if set(mode) & set("wax") and not empty:
                self._add("open", path)
            return file(path, mode, *args, **more)

        def init_db(path: Path) -> sqlite3.Connection:
            if not Path(f"{path}-shm").exists():
                self._add("queue", path, sqlite3.OperationalError("unable to open database file"))
            return queue(path)

        @contextmanager
        def transaction(conn: sqlite3.Connection) -> Iterator[None]:
            with writing(conn):
                yield
                full = sqlite3.OperationalError("database or disk is full")
                try:
                    self._add("transaction", "", full)
                except sqlite3.Error:
                    conn.execute("ROLLBACK")  # SQLite does so by itself
                    raise

        patch(os, "open", os_open)
        patch(builtins, "open", open_)
        patch(io, "open", open_)
        patch(db, "init_db", init_db)
        patch(db, "_writing", transaction)

    def _adds(self, name: str, real: Callable[..., None]) -> Callable[..., None]:
        def call(path: Any, *args: Any, **more: Any) -> None:
            if not (name == "mkdir" and os.path.exists(path)):
                self._add(name, args[0] if args and name != "mkdir" else path)
            real(path, *args, **more)

        return call

    def _add(self, how: str, what: Any, error: Exception | None = None) -> None:
        if self.fills is not None and self.fills(f"{how} {what}"):
            self.scene.disk, self.fills = 0.0, None
            self.scene.time.later(lambda: setattr(self.scene, "disk", 90.0), hours=1)
        if self.scene.disk == 0:
            self.refused.append(f"{how} {what}")
            raise error or OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), str(what))
        self.writes.append(f"{'sandbox' if self.scene.sandboxed else 'runner'}: {how} {what}")


@contextmanager
def with_an_end(seconds: float = 120) -> Iterator[None]:
    """A runner with a fault in it could go on for ever, and write its log until the disk is full.
    Played time doesn't stop it, as it may do so without a pause."""

    def over(*_: object) -> NoReturn:
        pytest.fail(f"the campaign did not end within {seconds:g} seconds")  # no Exception

    before = signal.signal(signal.SIGALRM, over)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)


def solved(record: RunRecord) -> Grading:
    return factories.grading().model_copy(
        update={
            "run_id": record.run_id, "verdict": "solved", "gates": [], "f2p_passed": 1,
            "failure_mode": "resolved",
        }
    )  # fmt: skip
