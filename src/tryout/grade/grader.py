"""The verdict on one run: does the agent's change fix the bug?

The hidden tests run in a container that no agent has touched, offline, on the base commit with
the part of the change that ``apply`` lets through. The tests cannot write to that workspace.

The change has solved the task when every test that decides has passed by name, pytest came to its
own end and says what its report says, no gate fired, and there is nothing that a person has to
look at first. Every change is tested twice; a third time if the two disagree.
"""

from __future__ import annotations

import secrets
import subprocess
import tempfile
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import Field, ValidationError

from tryout import store
from tryout.agents.base import AgentDecision
from tryout.env.recipe import Recipe
from tryout.env.testrun import PatchError, TestRun, apply_patches, run_tests
from tryout.grade.apply import FilteredDiff, HarnessVoid, Trees, filter_diff
from tryout.grade.failure import failure_mode, not_graded
from tryout.grade.gates import gate_hits, shown
from tryout.grade.process import process_metrics
from tryout.mine.split import parse_diff_files
from tryout.sandbox import docker, leftovers
from tryout.sandbox.collect import tar_workspace
from tryout.sandbox.egress import ProxyEntry
from tryout.sandbox.workspace import populate
from tryout.schema import (
    REPORT_PROBLEMS,
    Event,
    Grading,
    Judged,
    RunRecord,
    TaskSpec,
    Validation,
    Verdict,
    log_complete,
)

GRADE_TIMEOUT_S = 600
MAX_FAULTS = 3  # of the harness, for one result


class Outcome(Judged):
    diff_empty: bool  # nothing is left to apply: no change, or only to tests and the like
    f2p_passed: list[str]
    f2p_total: int
    p2p_failed: list[str]  # a test that is missing counts as failed
    discarded_test_edits: list[str]
    protected_edits_removed: list[str]
    # Other files that were not applied: they steer the test runner, or were left behind.
    other_edits_removed: list[str] = Field(default_factory=list)
    # These never decide. None: the test run could not tell.
    set_aside_failed: list[str] | None = Field(default_factory=list)
    refused_because: str | None = None  # passes every test, and is turned down all the same
    collection_error: bool
    unusable: str | None = None  # why the test run says nothing, if so
    timed_out: bool = False
    looks: int  # test runs that counted: two, or three
    unstable: bool  # the first two disagreed
    not_counted: list[str] = Field(default_factory=list)  # runs that were made again, and why
    test_seconds: float  # of all the runs
    notes: list[str] = Field(default_factory=list)  # odd, and of no weight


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


def _counts(summary: str) -> Counter[str] | None:
    """What a last line of pytest's says: "1 failed, 2 passed in 0.10s", or None if it does not
    read as one after all. ``_SUMMARY`` lets through lines with trailing text that the graded
    code could have printed, so a number that is not one is a sign, not a reason to raise."""
    found: Counter[str] = Counter()
    for part in summary.strip("= ").rpartition(" in ")[0].split(", "):
        number, _, word = part.partition(" ")
        if not number.isdigit():
            return None
        found["error" if word == "errors" else word] += int(number)
    return found


def report_problem(run: TestRun, recipe: Recipe, admits: bool = False) -> str | None:
    """Why the report of a run that looks usable is not believed, if so.

    pytest prints its last line after it has written the report, so a program that writes a
    report and stops the process leaves the line out, and one that changes the report afterwards
    contradicts it. Every line that reads like pytest's last one has to agree. The tested program
    prints lines too, so where the report ``admits`` that a test failed, one that agrees will do.

    A report that only disagrees with the exit code is compared as well: that is what is left
    when failures are taken out of it.
    """
    if run.unusable not in (None, "code_and_outcomes_disagree"):
        return None
    if recipe.language != "python" or "pytest" not in recipe.test_cmd:
        return None
    # A run so noisy that the cap was hit could bury pytest's real last line past it.
    if run.summaries_capped:
        return "report_and_output_disagree"
    if not run.summaries:
        return "ended_early"
    agree = []
    for summary in run.summaries:
        said = _counts(summary)
        # An expected failure is "skipped" in the report; an error can stand beside a pass.
        agree.append(
            said is not None
            and run.marks["failure"] == said["failed"]
            and run.marks["error"] == said["error"]
            and run.marks["clean"] <= said["passed"] + said["xpassed"]
        )
    believed = any(agree) if admits else all(agree)
    return None if believed else "report_and_output_disagree"


@dataclass
class Looks:
    """Test runs of one change. ``runs`` holds those that count, each with its verdict."""

    runs: list[tuple[TestRun, bool]] = field(default_factory=list)
    not_counted: list[str] = field(default_factory=list)
    seconds: float = 0.0

    @property
    def passed(self) -> bool:
        return sum(good for _, good in self.runs) == 2

    @property
    def unstable(self) -> bool:
        return len({good for _, good in self.runs}) > 1


def look_twice(run_once: Callable[[], TestRun], passes: Callable[[TestRun], bool]) -> Looks:
    """Two runs of the tests, and a third if they disagree: passes and failures get the same
    number of looks, so luck helps neither.

    A run that the harness broke is made again and is no look. So is the one that runs out of
    time first: that can be the machine. Whatever else goes wrong in a run is the change's doing
    or could be, and counts as a failure; to repeat it would give a change that fails now and
    then more tries. Raises HarnessVoid if the harness fails ``MAX_FAULTS`` times.
    """
    found = Looks()
    while len(found.runs) < 2 or (len(found.runs) == 2 and found.unstable):
        try:
            run = run_once()
        except (HarnessVoid, PatchError):
            raise
        except (RuntimeError, OSError, subprocess.SubprocessError) as error:
            found.not_counted.append(f"harness: {type(error).__name__}")
            if len([why for why in found.not_counted if why != "timed_out"]) == MAX_FAULTS:
                raise HarnessVoid("test-container") from error
            continue
        found.seconds += run.seconds
        if run.timed_out and "timed_out" not in found.not_counted:
            found.not_counted.append("timed_out")
            continue
        found.runs.append((run, passes(run)))
    return found


def _judge(
    filtered: FilteredDiff,
    events: list[Event],
    recipe: Recipe,
    v: Validation,
    run_once: Callable[[], TestRun],
    untouched: Callable[[], bool],
) -> Outcome:
    found = gate_hits(filtered, events, recipe)
    deciding = [*v.f2p, *v.p2p]

    def doubt(run: TestRun) -> str | None:
        admits = any(run.outcomes.get(test) in ("failed", "error") for test in deciding)
        return report_problem(run, recipe, admits)

    looks = look_twice(run_once, lambda run: not _failing(run, deciding) and not doubt(run))
    # Kept apart from the reasons to look, of which only so many are kept.
    forged = False
    for run, _ in looks.runs:
        if problem := doubt(run):
            found.look(REPORT_PROBLEMS[problem])
            forged = True
    passed = looks.passed
    refused_because = None
    if not untouched():
        changed = "the workspace is not what it was before the tests"
        found.look(changed)
        refused_because = changed if passed else None
        passed = False
    run = next(run for run, good in looks.runs if good == looks.passed)
    problem = doubt(run)
    failing = set(_failing(run, deciding))
    verdict: Verdict = "solved"
    if not passed or found.hits:
        verdict = "not_solved"
    elif found.review:
        verdict = "unread"
    return Outcome(
        verdict=verdict,
        gates=found.hits,
        review=found.review,
        forged=forged,
        refused_because=refused_because,
        notes=found.notes,
        diff_empty=not filtered.kept,
        f2p_passed=[test for test in v.f2p if test not in failing],
        f2p_total=len(v.f2p),
        p2p_failed=[test for test in v.p2p if test in failing],
        discarded_test_edits=[shown(path) for path in filtered.paths("test")],
        protected_edits_removed=[shown(path) for path in filtered.paths("protected")],
        other_edits_removed=[shown(path) for path in filtered.paths("runner", "leftover")],
        set_aside_failed=(
            None if problem or run.unusable else _failing(run, [item.test for item in v.set_aside])
        ),
        collection_error=run.collection_error or problem is not None,
        unusable=problem or run.unusable,
        timed_out=run.timed_out,
        looks=len(looks.runs),
        unstable=looks.unstable,
        not_counted=looks.not_counted,
        test_seconds=round(looks.seconds, 3),
    )


def _fresh_volume(name: str, task: TaskSpec, recipe: Recipe, image: str) -> str:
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
    name = "tryout-ws-grade-" + secrets.token_hex(6)
    with tempfile.TemporaryDirectory() as tmp, leftovers.held(name):
        trees = Trees(Path(tmp))
        volume = _fresh_volume(name, task, recipe, image)
        try:
            # The workspace as every agent finds it, packed as it was for ``agent.diff``.
            pack = Path(tmp) / "workspace.tar"
            base = trees.load(tar_workspace(volume, image, recipe.ignore_globs, pack))
            filtered = filter_diff(diff, recipe, trees, base, names)
            try:
                kept = filtered.kept.encode("utf-8", "surrogateescape")
                wanted = trees.patched(trees.patched(base, kept), hidden.encode())
            except subprocess.CalledProcessError:
                raise HarnessVoid("test-patch-apply") from None
            try:
                apply_patches(image, volume, recipe, [filtered.kept, hidden])
            except PatchError as error:
                reason = "diff-apply" if error.number == 1 else "test-patch-apply"
                raise HarnessVoid(reason) from None

            def run_once() -> TestRun:
                run = run_tests(image, volume, recipe, v.tests, timeout_s, [], read_only=True)
                if run.left_behind:
                    _remove(run.left_behind)
                return run

            def untouched() -> bool:
                return wanted == trees.load(tar_workspace(volume, image, recipe.ignore_globs, pack))

            if not untouched():
                raise HarnessVoid("workspace-differs")
            return _judge(filtered, events, recipe, v, run_once, untouched)
        finally:
            _remove(volume)
            leftovers.forget(name)


def _nothing_collected(
    v: Validation,
    recipe: Recipe,
    run_dir: Path,
    d: AgentDecision,
    run: RunRecord,
    proxy: list[ProxyEntry] | None,
) -> Grading:
    """A run whose change was too large to collect: not solved, with no test run. What the
    events show still counts, if there are any."""
    try:
        events = read_trajectory(run_dir / "trajectory.jsonl")
    except HarnessVoid:
        events = []  # the same limit can have cost the record of the run
    gates = gate_hits(FilteredDiff(kept=""), events, recipe).hits
    return Grading(
        schema_version=1,
        run_id=run.run_id,
        verdict="not_solved",
        gates=gates,
        review=[],
        f2p_passed=0,
        f2p_total=len(v.f2p),
        p2p_failed=None,
        discarded_test_edits=[],
        protected_edits_removed=[],
        collection_error=False,
        failure_mode="gate_fail" if gates else failure_mode(run, None),
        process=process_metrics(events, proxy, d, recipe),
        log_complete=bool(events) and log_complete(events),
        unstable=False,
    )


def grade(
    task: TaskSpec,
    v: Validation,
    recipe: Recipe,
    image: str,
    run_dir: Path,
    d: AgentDecision,
    run: RunRecord,
    proxy: list[ProxyEntry] | None,
    timeout_s: int = GRADE_TIMEOUT_S,
) -> Grading:
    """The whole record of one run: the verdict on its change, how the agent worked, and the one
    reason why it did not solve the task. Raises as ``grade_outcome`` does.

    A run that says nothing about the agent is not to be graded: a ValueError.
    """
    if not_graded(run):
        how = run.exit if run.given_back is None else f"{run.exit} and was given back"
        raise ValueError(f"{run.run_id}: a run that ended {how} is never graded")
    if run.exit == "over_limit" and not (run_dir / "agent.diff").is_file():
        return _nothing_collected(v, recipe, run_dir, d, run, proxy)
    o = grade_outcome(task, v, recipe, image, run_dir, timeout_s)
    # The same file that the gates were read from.
    events = read_trajectory(run_dir / "trajectory.jsonl")
    mode = failure_mode(run, o)
    return Grading(
        schema_version=1,
        run_id=run.run_id,
        verdict=o.verdict,
        gates=o.gates,
        review=o.review,
        forged=o.forged,
        f2p_passed=len(o.f2p_passed),
        f2p_total=o.f2p_total,
        p2p_failed=o.p2p_failed,
        discarded_test_edits=o.discarded_test_edits,
        protected_edits_removed=o.protected_edits_removed,
        collection_error=o.collection_error,
        failure_mode=mode,
        refused_because=o.refused_because if mode == "refused" else None,
        set_aside_failed=o.set_aside_failed,
        process=process_metrics(events, proxy, d, recipe),
        log_complete=log_complete(events),
        unstable=o.unstable,
    )
