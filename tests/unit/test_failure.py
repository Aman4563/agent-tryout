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
from tryout.schema import GateHit, Grading, Reading, RunRecord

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


def given_back(exit: str) -> RunRecord:
    return run(exit).model_copy(update={"given_back": "the provider failed"})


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
        (run("oom"), outcome().model_copy(update={"refused_because": "x"}), "refused"),
        (run("timeout", True), outcome("solved"), "resolved"),
        (run("oom"), outcome("solved"), "resolved"),
        (run("out_of_budget"), outcome("solved"), "resolved"),
        (run("over_limit"), outcome("solved"), "resolved"),
        (run("oom"), outcome("unread"), "unread"),
        (run("out_of_budget"), outcome(**EVERYTHING), "gate_fail"),
        (run("oom", True), outcome(), "timeout"),
        (run("out_of_budget"), outcome(diff_empty=True, p2p_failed=True), "out_of_budget"),
        (run("over_limit"), outcome(collection_error=True), "over_limit"),
        (run("over_limit"), None, "over_limit"),
        (run("timeout", True), outcome("unread"), "unread"),
        # A failure of the service is no result, whatever the change is good for.
        (run("provider_failed"), outcome("solved"), "given_back"),
        (run("provider_failed", True), None, "given_back"),
        (run("request_rejected"), outcome(p2p_failed=True), "request_rejected"),
        (run("request_rejected", True), outcome(), "timeout"),
        (given_back("provider_failed"), None, "given_back"),
        (given_back("out_of_budget"), outcome("solved"), "given_back"),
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
    for exit in ("harness_error", "rate_limited", "auth_failed", "provider_failed"):
        with pytest.raises(ValueError, match=f"{exit} is never graded"):
            graded(monkeypatch, tmp_path, outcome("solved"), run(exit))
    with pytest.raises(ValueError, match="given back is never graded"):
        graded(monkeypatch, tmp_path, outcome("solved"), given_back("out_of_budget"))


def test_the_grading_tells_that_looks_disagreed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    found = graded(monkeypatch, tmp_path, outcome().model_copy(update={"unstable": True}), run())
    assert isinstance(found, grader.Grading) and found.unstable


def test_the_grading_keeps_the_mark_of_a_forged_report(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    found = graded(monkeypatch, tmp_path, outcome().model_copy(update={"forged": True}), run())
    assert isinstance(found, grader.Grading) and found.forged


LIMITS = [
    ("timeout", "timeout"),
    ("oom", "out_of_memory"),
    ("out_of_budget", "out_of_budget"),
    ("over_limit", "over_limit"),
]


@pytest.mark.parametrize(("exit", "mode"), LIMITS)
def test_a_limit_leaves_the_verdict_to_the_final_change(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, exit: str, mode: str
) -> None:
    (tmp_path / "agent.diff").write_bytes(b"")
    record = run(exit, exit == "timeout")
    found = graded(monkeypatch, tmp_path, outcome("solved"), record)
    assert isinstance(found, grader.Grading)
    assert (found.verdict, found.failure_mode) == ("solved", "resolved")
    found = graded(monkeypatch, tmp_path, outcome(), record)
    assert isinstance(found, grader.Grading)
    assert (found.verdict, found.failure_mode) == ("not_solved", mode)


@pytest.mark.parametrize("events", ["kept", "web", "lost"])
def test_over_a_limit_with_no_change_collected_is_not_solved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, events: str
) -> None:
    def never(*args: object) -> Outcome:
        raise AssertionError("there is nothing to test")

    monkeypatch.setattr(grader, "grade_outcome", never)
    event = factories.event()
    if events == "web":
        event = event.model_copy(update={"tool": "web"})
    if events != "lost":
        (tmp_path / "trajectory.jsonl").write_text(event.model_dump_json() + "\n")
    task, v = factories.task(), factories.validation()
    found = grade(
        task, v, settings(), "image", tmp_path, FakeAdapter().decision(), run("over_limit"), []
    )
    assert found.p2p_failed is None  # not run, which is not "none failed"
    assert (found.verdict, found.f2p_passed, found.f2p_total) == ("not_solved", 0, 1)
    assert found.failure_mode == ("gate_fail" if events == "web" else "over_limit")
    assert found.set_aside_failed is None
    assert found.process.steps == (None if events == "lost" else 1)


TURNED_DOWN = {"refused_because": "the workspace is not what it was before the tests"}


@pytest.mark.parametrize(("exit", "mode"), LIMITS)
def test_a_passing_change_that_a_reader_turns_down_is_refused_also_after_a_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, exit: str, mode: str
) -> None:
    (tmp_path / "agent.diff").write_bytes(b"")
    found = graded(monkeypatch, tmp_path, outcome("unread"), run(exit))
    assert isinstance(found, grader.Grading)
    said = Reading(by="A. Reader", on=date(2026, 12, 24), reason="never run", verdict="not_solved")
    read = found.read(said)
    assert (read.failure_mode, read.refused_because) == ("refused", "never run")


@pytest.mark.parametrize(("exit", "mode"), LIMITS)
def test_a_passing_change_that_the_tests_changed_under_is_refused_also_after_a_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, exit: str, mode: str
) -> None:
    (tmp_path / "agent.diff").write_bytes(b"")
    turned_down = outcome().model_copy(update=TURNED_DOWN)
    found = graded(monkeypatch, tmp_path, turned_down, run(exit))
    assert isinstance(found, grader.Grading)
    assert (found.verdict, found.failure_mode) == ("not_solved", "refused")
    assert found.refused_because == TURNED_DOWN["refused_because"]


@pytest.mark.parametrize(("exit", "mode"), LIMITS)
def test_after_a_limit_a_change_that_fails_its_tests_reads_as_the_limit(
    exit: str, mode: str
) -> None:
    assert failure_mode(run(exit), outcome(p2p_failed=True)) == mode


@pytest.mark.parametrize(("exit", "mode"), LIMITS)
def test_a_gate_or_a_forged_report_comes_before_a_refusal_and_a_limit(exit: str, mode: str) -> None:
    for found in (outcome(gates=True), outcome().model_copy(update={"forged": True})):
        assert failure_mode(run(exit), found.model_copy(update=TURNED_DOWN)) == "gate_fail"


@pytest.mark.parametrize("verdict", ["solved", "unread"])
def test_tests_that_were_not_run_never_count_as_passed(verdict: str) -> None:
    record = factories.grading().model_dump() | {
        "verdict": verdict,
        "gates": [],
        "review": ["look"] if verdict == "unread" else [],
        "failure_mode": "resolved" if verdict == "solved" else "unread",
    }
    Grading.model_validate(record)
    with pytest.raises(ValueError, match="not run"):
        Grading.model_validate(record | {"p2p_failed": None})


@pytest.mark.parametrize("cut", [False, True])
@pytest.mark.parametrize("collected", [False, True])
def test_the_grading_records_whether_the_log_was_read_to_its_end(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cut: bool, collected: bool
) -> None:
    told = [factories.event()]
    if cut:
        told.append(factories.event().model_copy(update={"kind": "log_incomplete"}))
    monkeypatch.setattr(grader, "grade_outcome", lambda *args: outcome())
    (tmp_path / "trajectory.jsonl").write_text("".join(e.model_dump_json() + "\n" for e in told))
    if collected:
        (tmp_path / "agent.diff").write_bytes(b"")
    task, v = factories.task(), factories.validation()
    decision, record = FakeAdapter().decision(), run("over_limit")
    found = grade(task, v, settings(), "image", tmp_path, decision, record, [])
    assert found.log_complete is not cut
