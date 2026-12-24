"""One reason for every run, and the grading that carries it."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from tests.unit import factories
from tests.unit.test_apply import settings
from tryout.agents.fake import FakeAdapter
from tryout.grade import grader
from tryout.grade.failure import failure_mode
from tryout.grade.grader import Outcome, grade
from tryout.sandbox.egress import ProxyEntry
from tryout.schema import GateHit, Reading, RunRecord

HIT = GateHit(gate="web_use", evidence="WebFetch at 1.0 s")


def run(exit: str = "ok", timed_out: bool = False) -> RunRecord:
    return factories.run_record().model_copy(update={"exit": exit, "timed_out": timed_out})


def outcome(
    verdict: str = "not_solved",
    *,
    gates: bool = False,
    diff_empty: bool = False,
    collection_error: bool = False,
    p2p_failed: bool = False,
) -> Outcome:
    return Outcome(
        verdict=verdict,  # type: ignore[arg-type]
        gates=[HIT] if gates else [],
        review=["look"] if verdict == "unread" else [],
        diff_empty=diff_empty,
        f2p_passed=["a"] if verdict != "not_solved" else [],
        f2p_total=1,
        p2p_failed=["b"] if p2p_failed else [],
        discarded_test_edits=["tests/t.py"],
        protected_edits_removed=["LICENSE"],
        collection_error=collection_error,
        looks=2,
        unstable=False,
        set_aside_failed=["s"],
        test_seconds=1.0,
    )


EVERYTHING = dict(gates=True, diff_empty=True, collection_error=True, p2p_failed=True)


@pytest.mark.parametrize(
    ("record", "graded", "mode"),
    [
        (run("harness_error", True), outcome(**EVERYTHING), "harness_error"),
        (run("harness_error"), None, "harness_error"),
        (run("harness_error"), outcome("solved"), "harness_error"),
        (run("auth_failed"), None, "harness_error"),
        (run("rate_limited", True), None, "rate_limited"),
        (run("timeout", True), outcome(**EVERYTHING), "gate_fail"),
        (run("timeout", True), outcome(diff_empty=True, p2p_failed=True), "timeout"),
        (run("timeout"), outcome(), "timeout"),
        (run("error", True), outcome(), "timeout"),
        (run(), outcome(diff_empty=True, collection_error=True, p2p_failed=True), "no_change"),
        (run(), outcome(collection_error=True, p2p_failed=True), "build_break"),
        (run("error"), outcome(p2p_failed=True), "regression"),
        (run("oom"), outcome(), "out_of_memory"),
        (run("timeout", True), outcome("solved"), "resolved"),
        (run("oom"), outcome("solved"), "out_of_memory"),
        (run("timeout", True), outcome("unread"), "unread"),
    ],
)
def test_failure_mode_order(record: RunRecord, graded: Outcome | None, mode: str) -> None:
    assert failure_mode(record, graded) == mode


def test_a_run_that_should_have_been_graded_has_no_guessed_reason() -> None:
    with pytest.raises(ValueError, match="not graded"):
        failure_mode(run(), None)


def graded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, found: Outcome, record: RunRecord
) -> object:
    seen: list[tuple[object, ...]] = []

    def outcome_of(*args: object) -> Outcome:
        seen.append(args)
        return found

    monkeypatch.setattr(grader, "grade_outcome", outcome_of)
    (tmp_path / "trajectory.jsonl").write_text(factories.event().model_dump_json() + "\n")
    proxy = [ProxyEntry("t", "github.com", 443, "deny", "not-listed", 0, 0, 1, 10)]
    decision = FakeAdapter().decision()
    task, v, recipe = factories.task(), factories.validation(), settings(test_cmd_human="pytest")
    result = grade(task, v, recipe, "image", tmp_path, decision, record, proxy, timeout_s=7)
    assert seen == [(task, v, recipe, "image", tmp_path, 7)]
    return result


def test_a_grading_holds_the_outcome_the_process_and_the_reason(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    found = graded(monkeypatch, tmp_path, outcome(p2p_failed=True), run())
    assert isinstance(found, grader.Grading)
    assert found.run_id == factories.run_record().run_id
    assert (found.verdict, found.failure_mode, found.unstable) == (
        "not_solved",
        "regression",
        False,
    )
    assert (found.f2p_passed, found.f2p_total, found.p2p_failed) == (0, 1, ["b"])
    assert found.discarded_test_edits == ["tests/t.py"]
    assert found.set_aside_failed == ["s"] and not found.forged
    assert found.protected_edits_removed == ["LICENSE"]
    assert found.process.steps == 1 and found.process.ran_tests
    assert found.process.retrieval_attempts == ["deny:github.com"]


def test_a_reading_settles_the_reason_too(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    found = graded(monkeypatch, tmp_path, outcome("unread"), run())
    assert isinstance(found, grader.Grading) and found.failure_mode == "unread"
    said = Reading(by="A. Reader", on=date(2026, 12, 24), reason="never run", verdict="solved")
    read = found.read(said)
    assert (read.verdict, read.failure_mode) == ("solved", "resolved")
    refused = found.read(said.model_copy(update={"verdict": "not_solved"}))
    assert (refused.verdict, refused.failure_mode) == ("not_solved", "refused")


def test_a_run_that_says_nothing_about_the_agent_is_not_graded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for exit in ("harness_error", "rate_limited", "auth_failed"):
        with pytest.raises(ValueError, match=f"{exit} is never graded"):
            graded(monkeypatch, tmp_path, outcome("solved"), run(exit))


def test_the_grading_tells_that_looks_disagreed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    found = graded(monkeypatch, tmp_path, outcome().model_copy(update={"unstable": True}), run())
    assert isinstance(found, grader.Grading) and found.unstable


@pytest.mark.parametrize("verdict", ["solved", "unread", "not_solved"])
def test_a_run_out_of_memory_is_not_solved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, verdict: str
) -> None:
    found = graded(monkeypatch, tmp_path, outcome(verdict), run("oom"))
    assert isinstance(found, grader.Grading)
    assert (found.verdict, found.failure_mode) == ("not_solved", "out_of_memory")


def test_out_of_memory_does_not_hide_a_gate() -> None:
    assert failure_mode(run("oom"), outcome(gates=True)) == "gate_fail"
