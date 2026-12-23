"""The verdict on one run: does the agent's change fix the bug?

The hidden tests run in a container that no agent has touched, offline, on the base commit with
the part of the change that ``apply`` lets through. The run is resolved when every test that
decides has passed by name, pytest came to its own end, and no gate fired.
"""

from __future__ import annotations

import re
import secrets
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

from pydantic import Field, ValidationError

from tryout import store
from tryout.env.recipe import Recipe
from tryout.env.testrun import PatchError, TestRun, run_tests
from tryout.grade.apply import FilteredDiff, HarnessVoid, Trees, filter_diff
from tryout.grade.gates import gate_hits, shown
from tryout.mine.split import parse_diff_files
from tryout.sandbox import docker
from tryout.sandbox.collect import tar_workspace
from tryout.sandbox.workspace import populate
from tryout.schema import Event, GateHit, Strict, TaskSpec, Validation

GRADE_TIMEOUT_S = 600
# pytest's last line. It is written after the JUnit file, so a program that writes such a file
# itself and stops the process there leaves it out.
_PYTEST_END = re.compile(r"^(?:=+ )?\d+ [a-z]+(?:, \d+ [a-z]+)* in \d+\.\d+s\b", re.MULTILINE)


class Outcome(Strict):
    resolved: bool
    diff_empty: bool  # nothing is left to apply: no change, or only to tests and the like
    f2p_passed: list[str]
    f2p_total: int
    p2p_failed: list[str]  # a test that is missing counts as failed
    gates: list[GateHit]
    discarded_test_edits: list[str]
    protected_edits_removed: list[str]
    # Other files that were not applied: they steer the test runner, or were left behind.
    other_edits_removed: list[str] = Field(default_factory=list)
    set_aside_failed: list[str] = Field(default_factory=list)  # these never decide
    collection_error: bool
    unusable: str | None = None  # why the test run says nothing, if so
    timed_out: bool = False
    test_runs: int = 1
    manual_review: bool
    review: list[str] = Field(default_factory=list)  # what a person should look at


def read_trajectory(path: Path) -> list[Event]:
    """The agent's events. A run without them cannot be graded: nobody could say that it did not
    use the web."""
    try:
        with open(path, "rb") as lines:
            events = [Event.model_validate_json(line) for line in lines if line.strip()]
    except (OSError, ValidationError):
        raise HarnessVoid("trajectory-unreadable") from None
    if not events:
        raise HarnessVoid("trajectory-empty")
    return events


def _failing(run: TestRun, tests: list[str]) -> list[str]:
    if run.unusable is not None:
        return list(tests)
    return [test for test in tests if run.outcomes.get(test) != "passed"]


def ended_early(run: TestRun, recipe: Recipe) -> bool:
    """True for a run that looks usable, but in which pytest never came to its last line."""
    is_pytest = recipe.language == "python" and "pytest" in recipe.test_cmd
    return run.unusable is None and is_pytest and not _PYTEST_END.search(run.output_tail)


def decide_by_runs(
    run_once: Callable[[], TestRun], deciding: list[str], recipe: Recipe
) -> tuple[TestRun, int, bool]:
    """The run that counts, the number of runs, and whether they agreed.

    A test that is steady can still fail once in a while, and so can the machine. So a "not
    resolved" that rests on a single test, or on a run that cannot be used, is run again; if the
    two disagree, a third decides.
    """
    runs = [run_once()]
    failing = _failing(runs[0], deciding)
    broken = runs[0].unusable is not None and not runs[0].timed_out
    if (len(failing) != 1 and not broken) or ended_early(runs[0], recipe):
        return runs[0], 1, True
    while True:
        runs.append(run_once())
        passed = [not _failing(run, deciding) and not ended_early(run, recipe) for run in runs]
        for verdict in (True, False):
            if passed.count(verdict) == 2:
                return runs[passed.index(verdict)], len(runs), len(runs) == 2


def _judge(
    filtered: FilteredDiff,
    events: list[Event],
    recipe: Recipe,
    v: Validation,
    run_once: Callable[[], TestRun],
) -> Outcome:
    found = gate_hits(filtered, events, recipe)
    deciding = [*v.f2p, *v.p2p]
    if found.hits:  # the verdict stands, whatever the tests say
        run, count, agreed = run_once(), 1, True
    else:
        run, count, agreed = decide_by_runs(run_once, deciding, recipe)
    early = ended_early(run, recipe)
    if early:
        found.look("the test run stopped before pytest's own end")
    if not agreed:
        found.look("test runs of the same change disagreed")
    failing = set(_failing(run, deciding))
    return Outcome(
        resolved=not failing and not early and not found.hits,
        diff_empty=not filtered.kept,
        f2p_passed=[test for test in v.f2p if test not in failing],
        f2p_total=len(v.f2p),
        p2p_failed=[test for test in v.p2p if test in failing],
        gates=found.hits,
        discarded_test_edits=[shown(path) for path in filtered.paths("test")],
        protected_edits_removed=[shown(path) for path in filtered.paths("protected")],
        other_edits_removed=[shown(path) for path in filtered.paths("runner", "leftover")],
        set_aside_failed=_failing(run, [item.test for item in v.set_aside]),
        collection_error=run.collection_error or early,
        unusable="ended_early" if early else run.unusable,
        timed_out=run.timed_out,
        test_runs=count,
        manual_review=bool(found.review),
        review=found.review,
    )


def _fresh_volume(task: TaskSpec, recipe: Recipe, image: str) -> str:
    name = "tryout-ws-grade-" + secrets.token_hex(6)
    docker.volume_create(name, labels={"tryout.run": name})
    try:
        populate(name, task.repo, task.base_sha, recipe.prepare, image, recipe.env)
    except BaseException:
        docker.rm_by_label(name)
        raise
    return name


def _remove(name: str) -> None:
    if left := docker.rm_by_label(name):
        raise RuntimeError(f"could not remove {', '.join(left)}")


def _base_tar(task: TaskSpec, recipe: Recipe, image: str, dest: Path) -> Path:
    """The workspace as every agent finds it, packed as it was for ``agent.diff``."""
    volume = _fresh_volume(task, recipe, image)
    try:
        return tar_workspace(volume, image, recipe.ignore_globs, dest)
    finally:
        _remove(volume)


def grade_outcome(
    task: TaskSpec,
    v: Validation,
    recipe: Recipe,
    image: str,
    run_dir: Path,
    timeout_s: int = GRADE_TIMEOUT_S,
) -> Outcome:
    """Grade the ``agent.diff`` and ``trajectory.jsonl`` in ``run_dir``.

    Raises HarnessVoid if the harness made that impossible. Whatever the agent's change itself
    does, a broken build or a hanging test, is a result: not resolved.
    """
    if v.status != "valid" or not v.f2p or not v.tests or v.task_id != task.id:
        raise ValueError(f"{task.id} has no valid task to grade by")
    events = read_trajectory(run_dir / "trajectory.jsonl")
    try:
        diff = (run_dir / "agent.diff").read_bytes()
    except OSError:
        raise HarnessVoid("diff-missing") from None
    hidden = store.read_task(task.id)[2]
    names = {
        path for file in parse_diff_files(hidden) for path in (file.path, file.old_path) if path
    }
    with tempfile.TemporaryDirectory() as tmp:
        trees = Trees(Path(tmp))
        base = trees.load(_base_tar(task, recipe, image, Path(tmp) / "base.tar"))
        filtered = filter_diff(diff, recipe, trees, base, names)
        try:
            kept = filtered.kept.encode("utf-8", "surrogateescape")
            trees.patched(trees.patched(base, kept), hidden.encode())
        except subprocess.CalledProcessError:
            raise HarnessVoid("test-patch-apply") from None

    def run_once() -> TestRun:
        volume = _fresh_volume(task, recipe, image)
        try:
            run = run_tests(image, volume, recipe, v.tests, timeout_s, [filtered.kept, hidden])
            if run.left_behind:
                _remove(run.left_behind)
            return run
        except PatchError as error:
            raise HarnessVoid("diff-apply" if error.number == 1 else "test-patch-apply") from None
        finally:
            _remove(volume)

    return _judge(filtered, events, recipe, v, run_once)
