"""The verdict, from runs of the hidden tests that are made up here; tests/docker has real ones."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from tests.unit import factories
from tests.unit.test_apply import BASE, FIXED, settings
from tests.unit.trees import Tree, diff_of, tar_of
from tryout import config, store
from tryout.agents.base import RawArtifacts
from tryout.agents.fake import FakeAdapter
from tryout.env.testrun import PatchError, TestRun
from tryout.grade import grader
from tryout.grade.apply import HarnessVoid
from tryout.grade.grader import Outcome, ended_early, grade_outcome, read_trajectory
from tryout.schema import Event, SetAside

NEW, OLD, ASIDE = "tests.test_core::new", "tests.test_core::old", "tests.test_core::aside"
END = "===== 2 passed in 0.03s =====\n"
HIDDEN_PATCH = diff_of(BASE, {**BASE, "tests/test_core.py": "def new(): ...\n"}).decode()
SETTINGS = settings(test_cmd="python -m pytest --junitxml={junit} {tests}")


def made_run(**changes: object) -> TestRun:
    values: dict[str, object] = {
        "outcomes": {NEW: "passed", OLD: "passed", ASIDE: "passed"}, "exit_code": 0, "seconds": 1.0,
        "collection_error": False, "timed_out": False, "output_tail": END, "unusable": None,
        "left_behind": None,
    }  # fmt: skip
    return TestRun(**{**values, **changes})  # type: ignore[arg-type]


def failed(*names: str) -> TestRun:
    outcomes = {name: "failed" if name in names else "passed" for name in (NEW, OLD, ASIDE)}
    tail = "== 1 failed, 2 passed in 1.03s ==\n"
    return made_run(outcomes=outcomes, exit_code=1, output_tail=tail)


BROKEN = made_run(outcomes={}, exit_code=2, unusable="exit_code", collection_error=True)
HANGS = made_run(outcomes={}, exit_code=None, unusable="timed_out", timed_out=True)
PASSES = made_run()

Grade = Callable[..., Outcome]


@pytest.fixture
def grade(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Grade:
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path / "root")
    monkeypatch.setattr(grader, "_fresh_volume", lambda *args: "volume")
    monkeypatch.setattr(grader, "_remove", lambda name: None)

    def pack(volume: str, image: str, globs: list[str], dest: Path) -> Path:
        dest.write_bytes(tar_of(BASE))
        return dest

    monkeypatch.setattr(grader, "tar_workspace", pack)
    task = factories.task()
    store.write_task(task, "", HIDDEN_PATCH)
    validation = factories.validation().model_copy(
        update={"f2p": [NEW], "p2p": [OLD], "tests": ["tests/test_core.py"],
                "set_aside": [SetAside(test=ASIDE, group="f2p", reason="told nowhere")]}
    )  # fmt: skip

    def run(final: Tree, *runs: TestRun | Exception, events: list[Event] | None = None) -> Outcome:
        folder = tmp_path / "run"
        folder.mkdir(exist_ok=True)
        (folder / "agent.diff").write_bytes(diff_of(BASE, final))
        lines = [event.model_dump_json() for event in events or [factories.event()]]
        (folder / "trajectory.jsonl").write_text("\n".join(lines) + "\n")
        left: Iterator[TestRun | Exception] = iter(runs)
        seen: list[tuple[object, ...]] = []

        def fake(*args: object) -> TestRun:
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
            assert args[5][1] == HIDDEN_PATCH  # type: ignore[index]
        return outcome

    return run


FIX = {**BASE, "src/click/core.py": FIXED}


def test_a_fix_that_passes_is_resolved(grade: Grade) -> None:
    found = grade(FIX, PASSES)
    assert found.resolved and not found.manual_review and not found.diff_empty
    assert (found.f2p_passed, found.f2p_total, found.p2p_failed) == ([NEW], 1, [])


def test_a_missing_or_skipped_test_did_not_pass(grade: Grade) -> None:
    gone = made_run(outcomes={OLD: "passed"})
    assert not grade(FIX, gone, gone).resolved
    skipped = made_run(outcomes={NEW: "skipped", OLD: "passed"})
    assert not grade(FIX, skipped, skipped).resolved
    found = grade(FIX, failed(NEW, OLD))
    assert (found.resolved, found.f2p_passed, found.p2p_failed) == (False, [], [OLD])


def test_tests_set_aside_are_told_and_do_not_decide(grade: Grade) -> None:
    found = grade(FIX, failed(ASIDE))
    assert found.resolved and found.set_aside_failed == [ASIDE]


def test_a_gate_beats_passing_tests(grade: Grade) -> None:
    found = grade({**FIX, "conftest.py": "def pytest_runtest_call(): ...\n"}, PASSES)
    assert not found.resolved and found.f2p_passed == [NEW]
    assert [hit.gate for hit in found.gates] == ["test_tamper"]
    assert found.other_edits_removed == ["conftest.py"]
    event = factories.event().model_copy(update={"tool": "web"})
    assert not grade(FIX, PASSES, events=[event]).resolved


def test_an_edit_of_tests_alone_changes_nothing(grade: Grade) -> None:
    found = grade({**BASE, "tests/test_core.py": "x = 1\n"}, failed(NEW, OLD))
    assert found.diff_empty and found.discarded_test_edits == ["tests/test_core.py"]
    assert found.gates == []


@pytest.mark.parametrize(("runs", "resolved", "agreed"), [
    ([failed(NEW), failed(NEW)], False, True),
    ([failed(OLD), PASSES, PASSES], True, False),
    ([failed(OLD), PASSES, failed(OLD)], False, False),
    ([BROKEN, BROKEN], False, True),
    ([BROKEN, PASSES, PASSES], True, False),
    ([HANGS], False, True),
    ([failed(NEW, OLD)], False, True),
])  # fmt: skip
def test_a_verdict_that_rests_on_one_test_is_checked_again(
    grade: Grade, runs: list[TestRun], resolved: bool, agreed: bool
) -> None:
    found = grade(FIX, *runs)
    assert (found.resolved, found.test_runs) == (resolved, len(runs))
    assert found.manual_review is not agreed


def test_unusable_runs(grade: Grade) -> None:
    # All pass, but the exit code says otherwise.
    odd = made_run(exit_code=1, unusable="code_and_outcomes_disagree", collection_error=True)
    found = grade(FIX, odd, odd)
    assert not found.resolved and found.f2p_passed == [] and found.p2p_failed == [OLD]
    found = grade(FIX, BROKEN, BROKEN)
    assert found.collection_error and found.unusable == "exit_code" and not found.timed_out
    found = grade(FIX, HANGS)
    assert found.timed_out and not found.collection_error


def test_a_report_without_pytests_end_is_not_believed(grade: Grade) -> None:
    found = grade(FIX, made_run(output_tail="collected 2 items\n"))
    assert not found.resolved and found.collection_error and found.unusable == "ended_early"
    assert found.manual_review
    # Nor when it comes on a second look.
    found = grade(FIX, failed(NEW), made_run(output_tail=""))
    assert not found.resolved


@pytest.mark.parametrize(("tail", "early"), [
    ("x\n===== 5 passed in 0.03s =====\n", False),
    ("\n= 1 failed, 3 passed, 2 skipped, 1 warning in 61.20s (0:01:01) =\n", False),
    ("5 passed in 0.03s\n", False), ("5 passed", True), ("", True),
])  # fmt: skip
def test_pytests_last_line(tail: str, early: bool) -> None:
    assert ended_early(made_run(output_tail=tail), SETTINGS) is early
    other = SETTINGS.model_copy(update={"language": "typescript"})
    assert ended_early(made_run(output_tail=tail), other) is False


@pytest.mark.parametrize(("number", "reason"), [(1, "diff-apply"), (2, "test-patch-apply")])
def test_a_patch_that_fails_in_the_container_voids_the_run(
    grade: Grade, number: int, reason: str
) -> None:
    with pytest.raises(HarnessVoid, match=reason):
        grade(FIX, PatchError(number, 2, "no"))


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
    assert events[2].is_error and len(events[3].input or "") == 4096
