"""The result of a run that is kept. Its folder gets ``grading.json``, or its record says that the
fault was ours."""

from __future__ import annotations

import errno
import tempfile
from collections.abc import Callable
from pathlib import Path

from tryout import store
from tryout.campaign import clock, ending, machine
from tryout.campaign.journal import Journal
from tryout.campaign.setup import Setup
from tryout.grade.apply import HarnessVoid
from tryout.grade.failure import not_graded
from tryout.grade.grader import grade
from tryout.schema import Grading, Manifest, RunRecord
from tryout.secrets.redact import Redactor, scrub_tree


class Trouble(RuntimeError):
    """The run could not be graded: Docker did not answer or could not clean up, or the grader has
    a mistake. That says nothing about the run, which stays as it is and is graded later."""


def grade_kept(
    run: RunRecord,
    setup: Setup,
    made_with: Manifest,
    known: list[bytes],
    journal: Journal,
    stop: Callable[[], None],
) -> RunRecord:
    """Grade a run that is kept, unless it is graded or is not to be. Returns its record, which
    changes if our grader could not judge it: such a run is made again. ``stop`` is called if the
    grading held a key, before anything is written, so that a crash can't lose it. A grading for
    which there was no room counts for nothing, and is an OSError."""
    folder = store.run_dir(run.campaign, run.run_id)
    if not_graded(run) or (folder / "grading.json").is_file():
        return run
    task, agent = setup.tasks[run.task_id], setup.agents[run.config_id]
    began = clock.awake()
    try:
        found = grade(
            task.spec, task.validation, task.recipe, made_with.images[run.task_id], folder,
            agent.adapter.decision(), run, ending.proxy_log(folder), setup.campaign.grade_timeout_s,
        )  # fmt: skip
        data, held = _cleared(found, known)
    except HarnessVoid as void:
        _had_room(began)
        if void.reason == "test-container":
            raise Trouble("a test container failed three times") from void
        reason = f"not_graded: {void}, after the run ended {run.exit}"
        changed = run.model_copy(update={"exit": "harness_error", "harness_reason": reason})
        store.write_json_atomic(folder / "run.json", changed)
        journal.step("not graded", reason, changed)
        return changed
    except Exception as error:
        _had_room(began)
        if machine.for_want_of_room(error):
            raise
        raise Trouble(f"{type(error).__name__}: {error}") from error
    _had_room(began)
    if held:
        journal.step("a key was found", "in the grading, and redacted", run)
        stop()
    store.write_bytes_atomic(folder / "grading.json", data)
    journal.step("graded", found.failure_mode, run)
    return run


def _had_room(began: float) -> None:
    """On a full disk tests fail whatever the agent has done, and the grader does as well."""
    if machine.disk_was_full(began):
        raise OSError(errno.ENOSPC, "the disk was full while the run was graded")


def _cleared(found: Grading, known: list[bytes]) -> tuple[bytes, bool]:
    """The grading without anything that looks like a secret, and whether one was a key of ours.
    It quotes the agent's commands and file names."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "grading.json"
        store.write_json_atomic(path, found)
        held = Redactor(known, patterns=False).redact_file(path)
        _, left = scrub_tree(Path(tmp), known, keep_names=frozenset({path.name}))
        if left:
            raise RuntimeError("the grading could not be cleared of what looks like a secret")
        data = path.read_bytes()
    Grading.model_validate_json(data)  # still what the report can read
    return data, bool(held)
