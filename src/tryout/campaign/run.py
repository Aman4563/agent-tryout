"""One run of a job, from its sandbox to a folder in ``runs/``.

The folder is put together in staging, where ``run_once`` has cleared what the agent left of
secrets. It moves to its place in one step, once it says how the run ended. So a run without a
folder in ``runs/`` does not exist, and one that has a folder is whole.

What ``run_once`` returns is not lost to a full disk: each step after it waits for room and is done
again, in its place. Before that nothing waits. The containers of a run hold the key, and it may be
their own files that fill the disk. Such a run is void, and costs its job nothing.
"""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from tryout import config, store
from tryout.agents.base import RawArtifacts, prompt_text
from tryout.campaign import clock, ending, machine, words
from tryout.campaign.journal import Journal
from tryout.campaign.machine import WithRoom, at_once
from tryout.campaign.setup import Agent, Keys, Refused, Setup, Task
from tryout.queue.db import Job
from tryout.queue.governor import SECRET_TEXT
from tryout.sandbox import allowance, leftovers
from tryout.sandbox.container import RelaySetup
from tryout.sandbox.workspace import populate
from tryout.schema import Manifest, RunRecord, Usage, log_cut
from tryout.secrets.redact import Redactor, scrub_tree
from tryout.spike import DIFF, KeyLeftError, Plan, SpikeError, empty, run_once

_SECRET_LEFT = "secret_left: "  # noqa: S105 (a reason, not a secret)
_FIRST, _AGAIN = f"{SECRET_TEXT}: ", f"{SECRET_TEXT}_again: "  # the second one counts
_NEW = "new"  # where our own files wait to be looked through


def held_a_key(run: RunRecord) -> bool:
    """Whether what the run left held a form of a key that nothing had seen before."""
    return (run.harness_reason or "").startswith(_SECRET_LEFT)


def _nobody_asks() -> None:
    pass


def make(
    job: Job,
    setup: Setup,
    keys: Keys,
    made_with: Manifest,
    journal: Journal,
    with_room: WithRoom = at_once,
    starts: Callable[[], None] = _nobody_asks,
) -> RunRecord:
    """Run the agent once for ``job`` and keep what it left, with ``run.json``. Raises ``NoRoom``,
    before anything is started, if the run does not fit in the day's allowance. ``with_room`` waits
    for as long as the disk is full. ``starts`` is called when nothing is left to do before the
    agent."""
    run_id = str(job.run_id)
    folder = store.run_dir(job.campaign, run_id)
    if folder.exists():
        raise Refused(
            f"There is already a folder {folder}, and the queue knows nothing of it. Nothing was "
            "written over. Look at it, and move it away if it does not belong to this campaign."
        )
    task, agent = setup.tasks[job.task_id], setup.agents[job.config_id]
    d = agent.adapter.decision()
    facts: dict[str, Any] = {
        "schema_version": 1,
        "run_id": run_id,
        "campaign": job.campaign,
        "task_id": job.task_id,
        "config_id": job.config_id,
        "sample": job.sample,
        "attempt": job.runs,
        "isolation": "container",
        "cli_version": d.version,
        "cli_sha256": d.artifact.sha256,
        "image_digest": made_with.images[job.task_id],
        "started_at": clock.now(),
        "synthetic": agent.adapter.synthetic,
        "tool_sha": made_with.tool_sha,
    }
    staging = config.STAGING / run_id
    with leftovers.held(run_id):
        began = clock.awake()
        try:
            plan = _plan(run_id, task, agent, setup, keys, facts["image_digest"])
            with _booked(plan, with_room) as use:
                journal.step("agent starts", of=job)
                starts()
                try:
                    run_once(plan, use)
                finally:  # as it is now, and not after a wait for room
                    facts["ended_at"] = clock.now()
                    lost = ending.lost_to(machine.disk_was_full(began))
        except SpikeError as error:
            journal.step("not made", str(error), job)
            # A sleep of the computer or a full disk can be behind all of them but a key that was
            # left.
            if isinstance(error, KeyLeftError):
                lost = None
            elif machine.for_want_of_room(error):
                lost = ending.NO_ROOM
            what = "not_run: the run could not be made, for a reason of ours"
            facts |= _ours(facts, lost or what)
            with_room(lambda: staging.mkdir(parents=True, exist_ok=True))
        else:
            facts |= _told(staging, job, agent, setup, facts, keys, journal, lost, with_room)
        record = RunRecord.model_validate(facts)

        def keep() -> None:
            store.write_json_atomic(staging / "run.json", record)
            os.sync()  # what the folder holds is on the disk before the folder is in its place
            folder.parent.mkdir(parents=True, exist_ok=True)
            os.rename(staging, folder)

        with_room(keep)
    journal.step("kept", f"{record.exit}: {record.harness_reason or record.given_back or ''}", job)
    return record


def _plan(run_id: str, task: Task, agent: Agent, setup: Setup, keys: Keys, image: str) -> Plan:
    spec, recipe, cfg = task.spec, task.recipe, agent.cfg
    limit = setup.campaign.agent_timeout_s
    relay = None
    if keys.hosted is not None and cfg.limits is not None and not agent.adapter.synthetic:
        relay = RelaySetup(keys.hosted, cfg.model, cfg.limits, limit)
    return Plan(
        run_id=run_id,
        adapter=agent.adapter,
        cfg=cfg,
        prompt=prompt_text(spec.statement, spec.interface_names, recipe.test_cmd_human),
        egress_mode="enforce",
        image=image,
        fill=lambda volume: populate(
            volume, spec.repo, spec.base_sha, recipe.prepare, image, recipe.env
        ),
        ignore_globs=recipe.ignore_globs,
        timeout_s=limit,
        env={**recipe.env, **agent.adapter.decision().env},
        secret_env=dict(keys.scripted) if agent.adapter.synthetic else {},
        cred_file=None,
        relay=relay,
    )


@contextmanager
def _booked(plan: Plan, with_room: WithRoom) -> Iterator[allowance.Use]:
    if plan.relay is None:
        yield allowance.Use()  # it uses nothing of the allowance
        return
    try:
        with allowance.booked(plan.run_id, plan.relay.limits, with_room) as use:
            yield use
    except allowance.NoRoom:
        leftovers.forget(plan.run_id)  # nothing was started
        raise


def _ours(facts: dict[str, Any], reason: str) -> dict[str, Any]:
    """What is known of a run that a fault of ours ended, or its reading."""
    return {
        "model_id_reported": None,
        "wall_s": (facts["ended_at"] - facts["started_at"]).total_seconds(),
        "exit": "harness_error",
        "exit_code": None,
        "harness_reason": reason,
        "timed_out": False,
        "usage": _usage({"relay": None, "wall_s": None}),
    }


def _usage(meta: dict[str, Any]) -> Usage:
    """What a run used of which only the facts are kept: what the relay counted, if it did."""
    relay = meta["relay"] or {}
    counted = bool(relay) and not relay["estimated"]
    return Usage(
        input_tokens=relay["input_tokens"] if counted else None,
        output_tokens=relay["output_tokens"] if counted else None,
        cache_read_tokens=None,
        cache_write_tokens=None,
        cost_usd=0.0 if relay else None,
        cost_source="free" if relay else "unknown",
        model_ids=[],
        duration_ms=None if meta["wall_s"] is None else round(meta["wall_s"] * 1000),
        sources_agree=None,
    )


def _told(
    staging: Path,
    job: Job,
    agent: Agent,
    setup: Setup,
    facts: dict[str, Any],
    keys: Keys,
    journal: Journal,
    lost: str | None,
    with_room: WithRoom,
) -> dict[str, Any]:
    """What the run's own files say about it. The events that we read in them become a file too,
    made of what is cleared of secrets already: cutting a text could cut a secret in half.
    ``lost`` as for ``ending.read``."""
    new = staging / _NEW

    def read() -> tuple[dict[str, Any], bool]:
        shutil.rmtree(new, ignore_errors=True)  # of a try that had no room
        new.mkdir()
        return _read(staging, new, job, agent, setup, lost), _clear(new, keys.known())

    def move() -> None:
        for path in new.iterdir():
            os.replace(path, staging / path.name)
        new.rmdir()

    try:
        found, clear = with_room(read)
    except Exception as error:
        # Not the agent's fault, so the run is made again, and what there is stays for a person.
        journal.step("not read", repr(error), job)
        if new.exists():
            shutil.rmtree(new)
        what = f"not_read: {type(error).__name__} while the run was read"
        return _ours(facts, lost or what)
    if not clear:
        journal.step("a key was left", "everything but run.json is deleted", job)
        with_room(lambda: empty(staging))
        what = "the output held a key in a form that only reading it showed, and is deleted"
        return _ours(facts, _SECRET_LEFT + what)
    with_room(move)
    return found


def _read(
    staging: Path, new: Path, job: Job, agent: Agent, setup: Setup, lost: str | None
) -> dict[str, Any]:
    raw = RawArtifacts.of(staging)
    meta = json.loads((staging / "meta.json").read_text(encoding="utf-8"))
    whole = raw.native.is_file()
    events = list(agent.adapter.normalize(raw)) if whole else []
    if whole:
        lines = [event.model_dump_json().encode() + b"\n" for event in events]
        (new / "trajectory.jsonl").write_bytes(b"".join(lines))
    usage = agent.adapter.usage(raw) if whole else _usage(meta)
    if whole:  # the names in the agent's own log are its text
        named = ending.models(raw, agent.adapter, agent.cfg)
        usage = usage.model_copy(update={"model_ids": named})
    ended = ending.read(
        staging, agent.adapter, agent.cfg, events,
        pin=setup.campaign.model_pins.get(job.config_id), retried=_given_back(job), lost=lost,
    )  # fmt: skip
    if ending.filled_the_disk(meta["void_reason"]) and ending.answered(staging) is not False:
        # That is its own doing, whatever else went wrong: a full disk breaks everything.
        ended = ending.Ending("over_limit")
    elif ended.fault is not None and ending.is_secret_text(ended.fault):
        ended = _with_secret_text(job, staging, ended.fault)
    reason = ended.fault
    if ended.exit == "over_limit" and reason is None:
        reason = ending.limit_reason(meta["void_reason"])
    return {
        "model_id_reported": usage.model_ids[0] if usage.model_ids else None,
        "wall_s": meta["wall_s"],
        "exit": ended.exit,
        "exit_code": meta["exit"],
        "harness_reason": reason,
        "timed_out": meta["timed_out"],
        "log_cut": log_cut(events),
        "given_back": ended.given_back,
        "usage": usage,
    }


def _earlier(job: Job) -> list[RunRecord]:
    """The kept runs of the same task, agent and pass."""
    this = (job.task_id, job.config_id, job.sample)
    runs = store.list_runs(job.campaign)
    return [run for run in runs if (run.task_id, run.config_id, run.sample) == this]


def _given_back(job: Job) -> bool:
    """Whether this task, agent and pass had its one free run for the provider's faults."""
    return any(run.given_back is not None for run in _earlier(job))


def _with_secret_text(job: Job, staging: Path, fault: str) -> ending.Ending:
    """The end of a run in which something looks like a secret, so that not all of it can be kept.
    The agent may have meant nothing by it, and the job gets one more run. The second time it
    counts, or an agent could throw every bad run away: not solved, and without its change."""
    why = words.plain(fault)
    if not any((run.harness_reason or "").startswith(_FIRST) for run in _earlier(job)):
        return ending.Ending("harness_error", fault=_FIRST + why)
    (staging / DIFF).unlink(missing_ok=True)
    counts = f"the second time in this job, so this run counts: {why}"
    return ending.Ending("over_limit", fault=_AGAIN + counts)


def _clear(folder: Path, known: list[bytes]) -> bool:
    """Whether nothing in ``folder`` held a form of a key. What else looks like one is redacted."""
    held = Redactor(known, patterns=False).redact_tree(folder)
    _, left = scrub_tree(folder, known, keep_names=frozenset(p.name for p in folder.iterdir()))
    return not held and not left
