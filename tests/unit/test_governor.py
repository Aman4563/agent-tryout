"""What the governor does after each run. No agent runs, and the clock is made up."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from itertools import count
from pathlib import Path

import pytest
from pydantic import ValidationError

from tests.unit import factories
from tryout import config
from tryout.agents.base import ExitClass
from tryout.queue.governor import (
    Action,
    Done,
    Governor,
    HaltAll,
    HaltLane,
    Limits,
    PauseLane,
    Retry,
    load_limits,
)
from tryout.schema import RunRecord

T = datetime(2026, 11, 3, 22, 0, tzinfo=UTC)
ENDED = T - timedelta(minutes=5)  # the run whose end is decided on: its runner was killed then
LANES = {"one": "a", "two": "b", "three": "b"}
NUMBERS = count(1)


def governor(**limits: float) -> Governor:
    return Governor(LANES, Limits.model_validate(limits), clock=lambda: T)


def decide(
    g: Governor,
    exit: str = "ok",
    kind: str = "ok",
    reset: datetime | None = None,
    findings: int = 0,
    name: str = "one",
    given_back: str | None = None,
    relay_faults: int = 0,
    reason: str | None = None,
    run_id: str | None = None,
) -> list[Action]:
    """A new run each time, unless it is named."""
    record = factories.run_record().model_copy(
        update={
            "exit": exit, "config_id": name, "given_back": given_back, "harness_reason": reason,
            "ended_at": ENDED, "run_id": run_id or f"click-1.{name}.s1.a{next(NUMBERS)}",
        }
    )  # fmt: skip
    return g.decide(record, ExitClass(kind, reset), findings, relay_faults)  # type: ignore[arg-type]


@pytest.mark.parametrize("exit", ["ok", "error"])
def test_what_the_agent_did_is_done_and_not_tried_again(exit: str) -> None:
    assert decide(governor(), exit) == [Done()]


def test_scan_finding_halts_all() -> None:
    found = decide(governor(), "rate_limited", "rate_limited", findings=1)
    assert found == [HaltAll("redaction failure")]


def test_a_failed_sign_in_halts_the_lane_and_gives_the_attempt_back() -> None:
    wanted = [HaltLane("401: owner sign-in needed"), Retry(count_attempt=False)]
    assert decide(governor(), "auth_failed") == wanted
    assert decide(governor(), "error", "auth_failed") == wanted


@pytest.mark.parametrize(
    "reset",
    [None, T - timedelta(hours=1), datetime(2026, 11, 4)],
)
def test_without_a_usable_reset_time_the_pause_is_the_configured_one(
    reset: datetime | None,
) -> None:
    for minutes in (30, 90):
        g = governor(default_pause_minutes=minutes)
        pause = decide(g, "error", "rate_limited", reset)[0]
        assert pause == PauseLane(ENDED + timedelta(minutes=minutes))


FREE = Retry(count_attempt=False)
SOON = PauseLane(ENDED + timedelta(minutes=5))


def test_three_harness_errors_halt_lane() -> None:
    """What failed may pass, so there are ten minutes between the first and the third."""
    g = governor()
    assert decide(g, "harness_error") == [SOON, FREE]
    assert decide(g, "harness_error", name="two") == [SOON, FREE]
    assert decide(g, "harness_error") == [SOON, FREE]
    third = decide(g, "harness_error")
    assert third == [FREE, HaltLane("3 harness errors in a row")]
    # The other lane has its own count, and its two configs share it.
    assert decide(g, "harness_error", name="three") == [SOON, FREE]
    assert decide(g, "harness_error", name="two")[1:] == [HaltLane("3 harness errors in a row")]


@pytest.mark.parametrize(("hours", "waits"), [(23, 23), (24, 24), (25, 24), (24 * 365 * 70, 24)])
def test_no_pause_is_longer_than_the_limit(hours: int, waits: int) -> None:
    pause = decide(governor(), "rate_limited", "rate_limited", T + timedelta(hours=hours))[0]
    assert pause == PauseLane(T + timedelta(hours=waits))


@pytest.mark.parametrize("exit", ["provider_failed", "out_of_budget"])
def test_a_run_that_is_given_back_is_made_again_after_a_pause(exit: str) -> None:
    """Whatever ailed the provider, it gets some time to pass."""
    pause = PauseLane(ENDED + timedelta(minutes=30))
    assert decide(governor(), exit, given_back="the provider failed") == [pause, FREE]


@pytest.mark.parametrize(
    ("in_a_row", "minutes"), [(1, 30), (2, 60), (3, 120), (4, 240), (5, 360), (6, 360), (99, 360)]
)
def test_without_an_answer_the_pauses_grow_and_never_end(in_a_row: int, minutes: int) -> None:
    record = factories.run_record().model_copy(
        update={"exit": "harness_error", "config_id": "one", "harness_reason": "no_answer: x"}
    )
    found = governor().decide(record, ExitClass("error", None), 0, unanswered=in_a_row)
    assert found == [PauseLane(record.ended_at + timedelta(minutes=minutes)), FREE]


def test_a_run_that_is_decided_on_once_more_is_still_one_fault() -> None:
    """What was decided may not get into the queue at once, as on a full disk."""
    g = governor()
    for _ in range(5):
        assert decide(g, "harness_error", run_id="a") == [SOON, FREE]
    decide(g, "harness_error", run_id="b")
    for _ in range(5):
        stop = decide(g, "harness_error", run_id="c")
        assert stop == [FREE, HaltLane("3 harness errors in a row")]


@pytest.mark.parametrize("reason", ["no_answer: x", "secret_text: x", "asleep: x", "disk_full: x"])
def test_what_no_fault_of_ours_ended_is_none_of_the_faults_in_a_row(reason: str) -> None:
    g = governor()
    for each in (None, reason, None, reason, reason):
        assert not any(isinstance(a, HaltLane) for a in decide(g, "harness_error", reason=each))
    assert decide(g, "harness_error")[1:] == [HaltLane("3 harness errors in a row")]


def test_a_request_that_the_service_calls_wrong_stops_the_lane_at_once() -> None:
    found = decide(governor(), "harness_error", reason="service_refused: 404 from the service")
    assert found == [HaltLane("404 from the service"), FREE]


def test_the_relay_may_fail_twice_in_one_job_and_then_a_person_looks() -> None:
    """Or an agent that found out how to break it could earn one free run after the other."""
    for faults in (1, 2):
        assert decide(governor(), "harness_error", relay_faults=faults) == [SOON, FREE]
    stop = HaltLane("the relay failed 3 times in the same job")
    assert decide(governor(), "harness_error", relay_faults=3) == [FREE, stop]


def test_any_other_end_breaks_the_row_of_errors() -> None:
    g = governor()
    for exit in ("harness_error", "harness_error", "ok", "harness_error", "harness_error"):
        assert not any(isinstance(action, HaltLane) for action in decide(g, exit))


def test_the_limits_come_from_the_file_in_the_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert load_limits() == Limits()
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path)
    (tmp_path / "limits.yaml").write_text("max_containers: 1\ndisk_floor_gb: 5\n")
    assert load_limits() == Limits(max_containers=1, disk_floor_gb=5)
    (tmp_path / "limits.yaml").write_text("max_container: 1\n")
    with pytest.raises(ValidationError):
        load_limits()


@pytest.mark.parametrize(
    ("exit", "reason"),
    [("timeout", "the run used up its time"),
     ("oom", "the run used up its memory"),
     ("out_of_budget", "the run used up its token budget"),
     ("over_limit", "too much output, or a change or workspace over the size limits"),
     ("provider_failed", "the model's service failed, and the run is not made again"),
     ("request_rejected", "the model's service took a request of the agent for a wrong one")],
)  # fmt: skip
def test_a_limit_of_the_agents_is_its_result_and_is_not_retried(exit: str, reason: str) -> None:
    g = governor()
    assert decide(g, exit) == [Done(reason)]
    # Also where the agent's output reads like a rate limit, as a spent budget can.
    assert decide(g, exit, "rate_limited") == [Done(reason)]


def test_a_run_record_can_end_on_a_limit() -> None:
    for exit in ("out_of_budget", "over_limit", "provider_failed", "request_rejected"):
        RunRecord.model_validate({**factories.run_record().model_dump(), "exit": exit})
