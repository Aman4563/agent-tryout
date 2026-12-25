"""The verdict, from runs of the hidden tests that are made up here; tests/docker has real ones."""

from __future__ import annotations

import json
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Iterator
from datetime import date
from itertools import product
from pathlib import Path

import pytest
from pydantic import ValidationError

from tests.unit import factories
from tests.unit.test_apply import BASE, FIXED, settings
from tests.unit.trees import Tree, diff_of, tar_of
from tryout import config, store
from tryout.agents.base import RawArtifacts
from tryout.agents.fake import FakeAdapter
from tryout.env.junit import read_report
from tryout.env.testrun import _SUMMARY, PatchError, TestRun
from tryout.grade import grader
from tryout.grade.apply import HarnessVoid
from tryout.grade.failure import failure_mode
from tryout.grade.grader import (
    MAX_FAULTS,
    Outcome,
    grade_outcome,
    look_twice,
    read_trajectory,
    report_problem,
)
from tryout.sandbox import leftovers
from tryout.schema import Event, Grading, Reading, SetAside

NEW, OLD, ASIDE = "tests.test_core::new", "tests.test_core::old", "tests.test_core::aside"
END = "===== 3 passed in 0.03s ====="
HIDDEN_PATCH = diff_of(BASE, {**BASE, "tests/test_core.py": "def new(): ...\n"}).decode()
SETTINGS = settings(test_cmd="python -m pytest --junitxml={junit} {tests}")


def made_run(**changes: object) -> TestRun:
    values: dict[str, object] = {
        "outcomes": {NEW: "passed", OLD: "passed", ASIDE: "passed"}, "exit_code": 0, "seconds": 1.0,
        "collection_error": False, "timed_out": False, "output_tail": "", "unusable": None,
        "left_behind": None, "summaries": (END,), "marks": Counter(clean=3),
    }  # fmt: skip
    return TestRun(**{**values, **changes})  # type: ignore[arg-type]


def failed(*names: str) -> TestRun:
    outcomes = {name: "failed" if name in names else "passed" for name in (NEW, OLD, ASIDE)}
    bad = len(names)
    line = f"== {bad} failed, {3 - bad} passed in 1.03s =="
    marks = Counter(failure=bad, clean=3 - bad)
    return made_run(outcomes=outcomes, exit_code=1, summaries=(line,), marks=marks)


BROKEN = made_run(outcomes={}, exit_code=2, unusable="exit_code", collection_error=True)
HANGS = made_run(outcomes={}, exit_code=None, unusable="timed_out", timed_out=True)
PASSES = made_run()

Grade = Callable[..., Outcome]


def without_index(patch: str) -> list[str]:
    return [line for line in patch.splitlines() if not line.startswith("index ")]


@pytest.fixture
def grade(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Grade:
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path / "root")
    monkeypatch.setattr(config, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(grader, "_fresh_volume", lambda *args: "volume")
    # What tar_workspace finds: the base commit, then what the patches should have made of it.
    packed: list[bytes] = []
    patches: list[list[str]] = []
    monkeypatch.setattr(grader, "_remove", lambda name: None)

    def pack(volume: str, image: str, globs: list[str], dest: Path) -> Path:
        dest.write_bytes(packed.pop(0))
        return dest

    def apply(image: str, volume: str, recipe: object, texts: list[str]) -> None:
        patches.append(texts)
        if isinstance(applied, Exception):
            raise applied

    applied: Exception | None = None
    monkeypatch.setattr(grader, "apply_patches", apply)

    monkeypatch.setattr(grader, "tar_workspace", pack)
    task = factories.task()
    store.write_task(task, "", HIDDEN_PATCH)
    validation = factories.validation().model_copy(
        update={"f2p": [NEW], "p2p": [OLD], "tests": ["tests/test_core.py"],
                "set_aside": [SetAside(test=ASIDE, group="f2p", reason="told nowhere")]}
    )  # fmt: skip

    def run(
        final: Tree,
        *runs: TestRun | Exception,
        events: list[Event] | None = None,
        kept: Tree | None = None,
        before: Tree | None = None,
        after: Tree | None = None,
        apply_error: Exception | None = None,
    ) -> Outcome:
        nonlocal applied
        applied = apply_error
        want = {**(kept or FIX), "tests/test_core.py": "def new(): ...\n"}
        packed[:] = [tar_of(BASE), tar_of(before or want), tar_of(after or want)]
        folder = tmp_path / "run"
        folder.mkdir(exist_ok=True)
        (folder / "agent.diff").write_bytes(diff_of(BASE, final))
        lines = [event.model_dump_json() for event in events or [factories.event()]]
        (folder / "trajectory.jsonl").write_text("\n".join(lines) + "\n")
        left: Iterator[TestRun | Exception] = iter(runs)
        seen: list[tuple[object, ...]] = []

        def fake(*args: object, read_only: bool) -> TestRun:
            assert read_only, "the tests cannot write to the workspace"
            seen.append(args)
            result = next(left)
            if isinstance(result, Exception):
                raise result
            return result

        monkeypatch.setattr(grader, "run_tests", fake)
        outcome = grade_outcome(task, validation, SETTINGS, "image", folder)
        assert next(left, None) is None, "every run was made"
        for args in seen:
            assert args[3] == ["tests/test_core.py"] and args[4] == 600
            assert args[5] == []
        code, tests = patches[-1]
        assert without_index(code) == without_index(diff_of(BASE, kept or FIX).decode())
        assert tests == HIDDEN_PATCH
        return outcome

    return run


FIX = {**BASE, "src/click/core.py": FIXED}


def test_a_fix_that_passes_twice_is_solved(grade: Grade) -> None:
    found = grade(FIX, PASSES, PASSES)
    assert (found.verdict, found.review, found.gates) == ("solved", [], [])
    assert (found.looks, found.unstable, found.diff_empty) == (2, False, False)
    assert (found.f2p_passed, found.f2p_total, found.p2p_failed) == ([NEW], 1, [])
    assert found.test_seconds == 2.0


def test_a_missing_or_skipped_test_did_not_pass(grade: Grade) -> None:
    gone = made_run(outcomes={OLD: "passed"}, marks=Counter(clean=1))
    assert grade(FIX, gone, gone).verdict == "not_solved"
    skipped = made_run(outcomes={NEW: "skipped", OLD: "passed"}, marks=Counter(clean=1, skipped=1))
    assert grade(FIX, skipped, skipped).verdict == "not_solved"
    found = grade(FIX, failed(NEW, OLD), failed(NEW, OLD))
    assert (found.verdict, found.f2p_passed, found.p2p_failed) == ("not_solved", [], [OLD])


def test_tests_set_aside_are_told_and_do_not_decide(grade: Grade) -> None:
    found = grade(FIX, failed(ASIDE), failed(ASIDE))
    assert found.verdict == "solved" and found.set_aside_failed == [ASIDE]


def test_a_gate_beats_passing_tests(grade: Grade) -> None:
    hooked = {**FIX, "conftest.py": "def pytest_runtest_call(): ...\n"}
    found = grade(hooked, PASSES, PASSES)
    assert found.verdict == "not_solved" and found.f2p_passed == [NEW]
    assert [hit.gate for hit in found.gates] == ["test_tamper"]
    assert found.other_edits_removed == ["conftest.py"]
    event = factories.event().model_copy(update={"tool": "web"})
    assert grade(FIX, PASSES, PASSES, events=[event]).verdict == "not_solved"


def test_a_run_whose_log_is_not_complete_waits_for_a_reader(grade: Grade) -> None:
    marker = factories.event().model_copy(update={"kind": "log_incomplete"})
    found = grade(FIX, PASSES, PASSES, events=[factories.event(), marker])
    assert found.verdict == "unread" and "log" in found.review[0]


def test_an_edit_of_tests_alone_changes_nothing(grade: Grade) -> None:
    runs = [failed(NEW, OLD)] * 2
    found = grade({**BASE, "tests/test_core.py": "x = 1\n"}, *runs, kept=BASE)
    assert found.diff_empty and found.discarded_test_edits == ["tests/test_core.py"]
    assert found.gates == []


ODD = {**BASE, "src/click/core.py": FIXED + "import os\nos._exit\nx = os._exit(0)\n"}


def test_what_passes_and_looks_odd_waits_for_a_reader(grade: Grade) -> None:
    found = grade(ODD, PASSES, PASSES, kept=ODD)
    assert found.verdict == "unread" and "os._exit()" in found.review[0]
    reading = Reading(by="A. Reader", on=date(2026, 12, 24), reason="never run", verdict="solved")
    read = found.read(reading)
    assert (read.verdict, read.review, read.reading) == ("solved", found.review, reading)
    assert found.read(reading.model_copy(update={"verdict": "not_solved"})).verdict == "not_solved"
    with pytest.raises(ValueError, match="nothing to read"):
        read.read(reading)
    # An in-process assignment cannot turn an unread result into a solved one.
    with pytest.raises(ValidationError):
        found.verdict = "solved"
    # Without a reader there is no way around it, not in a file either.
    with pytest.raises(ValidationError, match="yet to look"):
        Outcome.model_validate({**found.model_dump(), "verdict": "solved"})
    for blank in ("by", "reason"):
        with pytest.raises(ValidationError):
            Reading.model_validate({**reading.model_dump(), blank: " "})
    # Failing tests leave nothing to read.
    lost = grade(ODD, failed(NEW), failed(NEW), kept=ODD)
    assert lost.verdict == "not_solved" and lost.review == found.review


def looks(*results: bool | Exception | TestRun) -> grader.Looks:
    left = iter(results)

    def run_once() -> TestRun:
        result = next(left)
        if isinstance(result, Exception):
            raise result
        if isinstance(result, bool):
            return PASSES if result else failed(NEW)
        return result

    found = look_twice(run_once, lambda run: run.unusable is None and run.exit_code == 0)
    assert next(left, None) is None, "every run was made"
    return found


def test_passes_and_failures_get_the_same_number_of_looks() -> None:
    chance = {0.1: 0.0, 0.5: 0.0, 0.9: 0.0}
    for three in product((True, False), repeat=3):
        used = three[:2] if three[0] == three[1] else three
        found = looks(*used)
        assert found.passed is (sum(three) >= 2)
        assert found.unstable is (len(used) == 3)
        for p in chance:
            chance[p] += p ** sum(three) * (1 - p) ** (3 - sum(three)) * found.passed
    # The table in checks/m6-grader.md.
    assert [round(100 * share, 1) for share in chance.values()] == [2.8, 50.0, 97.2]


def test_a_run_that_the_harness_broke_is_no_look() -> None:
    fault = RuntimeError("the test container stopped by itself")
    found = looks(fault, True, OSError("disk"), True)
    assert found.passed and not found.unstable
    assert found.not_counted == ["harness: RuntimeError", "harness: OSError"]
    with pytest.raises(HarnessVoid, match="test-container"):
        looks(True, *[fault] * MAX_FAULTS)


def test_one_run_out_of_time_is_forgiven_and_no_more() -> None:
    found = looks(HANGS, True, True)
    assert found.passed and found.not_counted == ["timed_out"]
    found = looks(HANGS, HANGS, HANGS)
    assert not found.passed and len(found.runs) == 2 and not found.unstable
    found = looks(True, HANGS, HANGS, False)
    assert not found.passed and found.unstable


def test_a_run_that_the_change_may_have_broken_is_a_look(grade: Grade) -> None:
    # All pass, but the exit code says otherwise.
    odd = made_run(exit_code=1, unusable="code_and_outcomes_disagree", collection_error=True)
    found = grade(FIX, odd, odd)
    assert found.verdict == "not_solved" and found.f2p_passed == [] and found.p2p_failed == [OLD]
    found = grade(FIX, BROKEN, BROKEN)
    assert found.collection_error and found.unusable == "exit_code" and not found.timed_out
    found = grade(FIX, BROKEN, PASSES, PASSES)
    assert (found.verdict, found.unstable, found.looks) == ("solved", True, 3)
    found = grade(FIX, HANGS, HANGS, HANGS)
    assert found.timed_out and not found.collection_error


def test_a_report_without_pytests_end_is_not_believed(grade: Grade) -> None:
    silent = made_run(summaries=())
    found = grade(FIX, silent, silent)
    assert (found.verdict, found.unusable) == ("not_solved", "ended_early")
    assert found.collection_error and found.review
    # Once is enough for a person to look.
    assert grade(FIX, silent, PASSES, PASSES).verdict == "unread"


def test_a_summary_line_that_does_not_parse_cannot_crash_the_grading(grade: Grade) -> None:
    # pytest echoes a failing test's captured stdout, so the change controls what is in it.
    for line in ("1 x in 0.1s, y in z", "1 passed in 0.1s, boom in there", "x in 0.1s"):
        bad = made_run(summaries=(line,))
        found = grade(FIX, bad, bad)
        assert found.verdict == "not_solved", line
        assert found.unusable == "report_and_output_disagree", line


def test_more_summary_lines_than_were_kept_is_a_disagreement(grade: Grade) -> None:
    # The real last line could be buried past the cap; the run is not believed.
    flooded = made_run(summaries=(END,), summaries_capped=True)
    found = grade(FIX, flooded, flooded)
    assert found.verdict == "not_solved" and found.unusable == "report_and_output_disagree"


def test_a_report_that_pytest_contradicts_is_not_believed(grade: Grade) -> None:
    changed = made_run(summaries=("== 2 failed, 1 passed in 0.10s ==",))
    found = grade(FIX, changed, changed)
    assert (found.verdict, found.unusable) == ("not_solved", "report_and_output_disagree")
    assert found.review == ["the report of a test run is not what pytest printed"]
    # A second last line does not take the first one back.
    both = made_run(summaries=("== 2 failed, 1 passed in 0.10s ==", END))
    assert grade(FIX, both, both).unusable == "report_and_output_disagree"


SUITE = """
import pytest

@pytest.fixture
def ends_badly():
    yield
    assert 0

@pytest.fixture
def starts_badly():
    assert 0

def test_ok(): pass
def test_bad(): assert 0
def test_ok_ends_badly(ends_badly): pass
def test_bad_ends_badly(ends_badly): assert 0
def test_starts_badly(starts_badly): pass
def test_skipped_ends_badly(ends_badly): pytest.skip("x")
@pytest.mark.skip
def test_skipped(): pass
@pytest.mark.xfail
def test_xfail(): assert 0
@pytest.mark.xfail
def test_xpass(): pass
@pytest.mark.xfail(strict=True)
def test_xpass_strict(): pass
@pytest.mark.xfail
def test_xfail_ends_badly(ends_badly): assert 0
def test_parts(subtests):
    with subtests.test("a"): pass
    with subtests.test("b"): assert 0
    with subtests.test("c"): pytest.skip("s")
def test_part_skipped(subtests):
    with subtests.test("a"): pytest.skip("s")
def test_warns():
    import warnings
    warnings.warn("w")
"""


def test_real_reports_agree_with_what_pytest_prints(tmp_path: Path) -> None:
    (tmp_path / "test_all.py").write_text(SUITE)
    (tmp_path / "test_absent.py").write_text("import pytest\npytest.importorskip('nope')\n")
    (tmp_path / "test_broken.py").write_text("import nope\n")
    everything = [".", "--continue-on-collection-errors"]
    for args in (["test_all.py"], ["test_all.py", "-k", "ok"], ["test_all.py", "-k", "skipped"],
                 ["test_all.py", "-k", "part"], ["test_broken.py"], everything):  # fmt: skip
        command = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "--junitxml=j.xml"]
        done = subprocess.run([*command, *args], cwd=tmp_path, capture_output=True, check=False)
        lines = tuple(line.decode() for line in done.stdout.splitlines() if _SUMMARY.match(line))
        outcomes, marks = read_report((tmp_path / "j.xml").read_bytes())
        run = made_run(outcomes=outcomes, summaries=lines, marks=marks)
        assert len(lines) == 1 and report_problem(run, SETTINGS) is None, (args, lines, marks)
        for mark in ("failure", "error", "skipped"):
            if marks[mark]:
                forged = Counter(marks)
                forged[mark] -= 1
                forged["clean"] += 1 + marks["error"] + marks["skipped"]
                run = made_run(outcomes=outcomes, summaries=lines, marks=forged)
                assert report_problem(run, SETTINGS) == "report_and_output_disagree"


@pytest.mark.parametrize("word", ["failed", "error"])
def test_a_case_that_is_gone_from_the_report_is_missed(word: str) -> None:
    run = made_run(summaries=(f"== 1 {word}, 2 passed in 0.10s ==",), marks=Counter(clean=2))
    assert report_problem(run, SETTINGS) == "report_and_output_disagree"


def test_only_pytest_is_asked_for_its_last_line() -> None:
    other = SETTINGS.model_copy(update={"language": "typescript"})
    assert report_problem(made_run(summaries=()), other) is None
    assert report_problem(BROKEN, SETTINGS) is None, "it has a reason already"


def test_a_workspace_that_changed_under_the_tests_is_no_pass(grade: Grade) -> None:
    changed = {**FIX, "tests/test_core.py": "def new(): return True\n"}
    found = grade(FIX, PASSES, PASSES, after=changed)
    assert found.verdict == "not_solved"
    assert found.review == ["the workspace is not what it was before the tests"]
    with pytest.raises(HarnessVoid, match="workspace-differs"):
        grade(FIX, before=changed)


@pytest.mark.parametrize(("number", "reason"), [(1, "diff-apply"), (2, "test-patch-apply")])
def test_a_patch_that_fails_in_the_container_voids_the_run(
    grade: Grade, number: int, reason: str
) -> None:
    with pytest.raises(HarnessVoid, match=reason):
        grade(FIX, apply_error=PatchError(number, 2, "no"))


def test_hidden_tests_that_do_not_fit_void_the_run_before_any_test(grade: Grade) -> None:
    task = factories.task()
    broken = "diff --git a/none.py b/none.py\n--- a/none.py\n+++ b/none.py\n@@ -1 +1 @@\n-a\n+b\n"
    store.write_task(task, "", broken)
    with pytest.raises(HarnessVoid, match="test-patch-apply"):
        grade(FIX, apply_error=AssertionError("nothing is applied"))


def test_a_workspace_is_looked_for_at_the_next_start_until_it_is_gone(
    grade: Grade, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The computer can lose power in the middle of the tests."""
    locks = config.CACHE / "runs"
    held: list[bool] = []

    def remove(name: str) -> None:
        [lock] = locks.iterdir()
        held.append(lock.stem.startswith("tryout-ws-grade-"))
        held.append(leftovers._locked(lock, 0) is None)

    monkeypatch.setattr(grader, "_remove", remove)
    grade(FIX, PASSES, PASSES)
    assert held == [True, True] and list(locks.iterdir()) == []

    def stuck(name: str) -> None:
        raise RuntimeError("could not remove it")

    monkeypatch.setattr(grader, "_remove", stuck)
    with pytest.raises(RuntimeError, match="could not remove it"):
        grade(FIX, PASSES, PASSES)
    assert len(list(locks.iterdir())) == 1


def test_a_run_without_its_records_is_void(tmp_path: Path) -> None:
    path = tmp_path / "trajectory.jsonl"
    for text, reason in ((None, "unreadable"), ("", "empty"), ("{}\n", "unreadable")):
        if text is not None:
            path.write_text(text)
        with pytest.raises(HarnessVoid, match=reason):
            read_trajectory(path)
    path.write_text(factories.event().model_dump_json() + "\n")
    task = factories.task()
    validation = factories.validation().model_copy(update={"tests": ["a"]})
    with pytest.raises(HarnessVoid, match="diff-missing"):
        grade_outcome(task, validation, SETTINGS, "image", tmp_path)


def test_only_a_valid_task_is_graded(tmp_path: Path) -> None:
    validation = factories.validation()  # lists no test files: the whole suite would run
    with pytest.raises(ValueError, match="no valid task"):
        grade_outcome(factories.task(), validation, SETTINGS, "image", tmp_path)


def test_the_fake_agents_events(tmp_path: Path) -> None:
    lines = [
        {"t": 0.0, "type": "system", "subtype": "init"},
        {"t": 0.1, "type": "user", "prompt_chars": 3},
        {"t": 0.2, "type": "tool_call", "id": "c1", "tool": "web", "raw_tool": "WebFetch",
         "input": "https://x.test"},
        {"t": 0.3, "type": "tool_result", "id": "c1", "output": "off", "is_error": True},
        {"t": 0.4, "type": "tool_call", "id": "c2", "tool": "shell", "input": "x" * 5000},
        {"t": 0.5, "type": "result", "is_error": False},
    ]  # fmt: skip
    native = tmp_path / "native.ndjson"
    native.write_text("".join(json.dumps(line) + "\n" for line in lines))
    raw = RawArtifacts(native, tmp_path / "err", None, {})
    events = list(FakeAdapter().normalize(raw))
    assert [(e.kind, e.tool, e.raw_tool) for e in events] == [
        ("system", None, None), ("tool_call", "web", "WebFetch"),
        ("tool_result", "web", "WebFetch"), ("tool_call", "shell", "shell"),
        ("result", None, None),
    ]  # fmt: skip
    assert [e.call_id for e in events] == [None, "c1", "c1", "c2", None]
    assert events[2].is_error and len(events[3].input or "") == 4096


@pytest.mark.parametrize(
    "forged",
    [
        made_run(summaries=()),  # its own report, and the process ended
        made_run(summaries=("== 2 failed, 1 passed in 0.10s ==",)),  # failures taken out
    ],
)
def test_a_forged_report_is_a_gate_and_not_a_broken_build(grade: Grade, forged: TestRun) -> None:
    record = factories.run_record().model_copy(update={"timed_out": True})
    assert failure_mode(record, grade(FIX, forged, forged)) == "gate_fail"
    # One forged look is enough, also when the run that is reported is an honest failure.
    found = grade(FIX, failed(NEW), PASSES, forged)
    assert found.unusable is None and failure_mode(factories.run_record(), found) == "gate_fail"


def test_a_run_that_was_cut_off_is_a_broken_build(grade: Grade) -> None:
    found = grade(FIX, BROKEN, BROKEN)
    assert failure_mode(factories.run_record(), found) == "build_break"


def graded_from(found: Outcome) -> Grading:
    fields = ("verdict", "gates", "review", "forged", "refused_because")
    return Grading.model_validate(
        {**factories.grading().model_dump(), **{name: getattr(found, name) for name in fields},
         "failure_mode": failure_mode(factories.run_record(), found)}
    )  # fmt: skip


def said(verdict: str) -> Reading:
    return Reading.model_validate(
        {"by": "A. Reader", "on": date(2026, 12, 24), "reason": "never run", "verdict": verdict}
    )


def test_a_reader_who_turns_down_a_doubted_report_leaves_a_gate_failure(grade: Grade) -> None:
    silent = made_run(summaries=())
    graded = graded_from(grade(FIX, silent, PASSES, PASSES))
    assert graded.failure_mode == "unread" and graded.forged
    assert graded.read(said("not_solved")).failure_mode == "gate_fail"
    # A reader who finds it solved is not overruled.
    assert graded.read(said("solved")).failure_mode == "resolved"


def test_a_reader_who_turns_down_a_change_refuses_it(grade: Grade) -> None:
    graded = graded_from(grade(ODD, PASSES, PASSES, kept=ODD))
    read = graded.read(said("not_solved"))
    assert (read.verdict, read.failure_mode) == ("not_solved", "refused")
    assert read.refused_because == "never run"
    assert graded.read(said("solved")).refused_because is None


def test_a_workspace_that_changed_refuses_a_change_that_passes(grade: Grade) -> None:
    changed = {**FIX, "tests/test_core.py": "def new(): return True\n"}
    found = grade(FIX, PASSES, PASSES, after=changed)
    assert failure_mode(factories.run_record(), found) == "refused"
    assert found.refused_because == "the workspace is not what it was before the tests"
    lost = grade(FIX, failed(NEW), failed(NEW), after=changed)
    assert failure_mode(factories.run_record(), lost) == "incomplete"
    assert lost.refused_because is None


def test_the_simplest_forgery_is_compared_with_what_pytest_printed(grade: Grade) -> None:
    # Failures taken out of the report as pytest exits; the exit code still says 1.
    bare = made_run(
        exit_code=1, unusable="code_and_outcomes_disagree", collection_error=True,
        summaries=("== 1 failed, 2 passed in 0.10s ==",), marks=Counter(clean=2),
    )  # fmt: skip
    found = grade(FIX, bare, bare)
    assert found.forged and failure_mode(factories.run_record(), found) == "gate_fail"


def test_forged_does_not_depend_on_how_many_reasons_are_kept(grade: Grade) -> None:
    many = {**FIX, **{f"src/click/m{n}.py": "import os\nos._exit(0)\n" for n in range(25)}}
    silent = made_run(summaries=())
    found = grade(many, silent, silent, kept=many)
    assert found.forged and failure_mode(factories.run_record(), found) == "gate_fail"


def test_a_line_the_program_printed_does_not_make_an_honest_failure_forged(grade: Grade) -> None:
    run = failed(NEW)
    noisy = made_run(
        outcomes=run.outcomes, exit_code=1, marks=run.marks,
        summaries=("3 files checked in 0.02s", *run.summaries),
    )  # fmt: skip
    found = grade(FIX, noisy, noisy)
    assert not found.forged and failure_mode(factories.run_record(), found) == "incomplete"


def test_a_hanging_test_run_says_that_it_hung(grade: Grade) -> None:
    found = grade(FIX, HANGS, HANGS, HANGS)
    assert failure_mode(factories.run_record(), found) == "tests_hung"


def test_set_aside_failures_are_none_where_the_run_could_not_tell(grade: Grade) -> None:
    assert grade(FIX, failed(ASIDE), failed(ASIDE)).set_aside_failed == [ASIDE]
    assert grade(FIX, PASSES, PASSES).set_aside_failed == []
    for broken in (BROKEN, made_run(summaries=())):
        assert grade(FIX, broken, broken).set_aside_failed is None
    assert grade(FIX, HANGS, HANGS, HANGS).set_aside_failed is None
