"""Grading a run that is kept: what is written, and what follows if it can't be done."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tests.unit import campaign_world as world
from tests.unit import factories
from tryout import config, store
from tryout.campaign import grading
from tryout.campaign.grading import Trouble, grade_kept
from tryout.campaign.journal import Journal
from tryout.campaign.setup import Setup, load
from tryout.grade.apply import HarnessVoid
from tryout.schema import GateHit, Grading, RunRecord

KEY = world.HOSTED["api_token"]
JOURNAL = Journal(world.CAMPAIGN, print, {"hosted": "opencode"})


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Setup:
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path / "root")
    monkeypatch.setattr(config, "STAGING", tmp_path / "cache" / "staging")
    monkeypatch.setattr(config, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(config, "LOGS", tmp_path / "cache" / "logs")
    world.build(tmp_path / "root", world.HOSTED_CONFIG)
    return load(world.CAMPAIGN)


def kept(**changes: Any) -> tuple[RunRecord, Path]:
    run = factories.run_record().model_copy(
        update={
            "campaign": world.CAMPAIGN, "run_id": "click-1.hosted.s1.a1", "task_id": "click-1",
            "config_id": "hosted", "exit": "ok", "harness_reason": None, "timed_out": False,
            **changes,
        }
    )  # fmt: skip
    folder = store.run_dir(run.campaign, run.run_id)
    store.write_json_atomic(folder / "run.json", run)
    return run, folder


def result(**changes: Any) -> Grading:
    solved = {"verdict": "solved", "gates": [], "f2p_passed": 1, "failure_mode": "resolved"}
    update = {"run_id": "click-1.hosted.s1.a1", **solved, **changes}
    return Grading.model_validate({**factories.grading().model_dump(), **update})


def look(run: RunRecord, setup: Setup, stop: Callable[[], None] = lambda: None) -> RunRecord:
    return grade_kept(run, setup, world.made_with(setup), [KEY.encode()], JOURNAL, stop)


def read(folder: Path) -> RunRecord:
    return RunRecord.model_validate_json((folder / "run.json").read_bytes())


@pytest.mark.parametrize("log", [None, ""])
def test_the_grader_gets_what_the_campaign_says(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, log: str | None
) -> None:
    asked: list[tuple[Any, ...]] = []

    def grade(*args: Any) -> Grading:
        asked.append(args)
        return result()

    monkeypatch.setattr(grading, "grade", grade)
    run, folder = kept()
    if log is not None:
        (folder / "proxy.jsonl").write_text(log)
    assert look(run, setup) == run
    task, d = setup.tasks["click-1"], setup.agents["hosted"].adapter.decision()
    # An empty log of connections says that there were none, a missing one says nothing.
    proxy = None if log is None else []
    limit = setup.campaign.grade_timeout_s
    expected = (task.spec, task.validation, task.recipe, world.IMAGE, folder, d, run, proxy, limit)
    assert asked == [expected]
    assert Grading.model_validate_json((folder / "grading.json").read_bytes()) == result()
    # And it is not graded again.
    look(run, setup)
    assert len(asked) == 1


@pytest.mark.parametrize(
    "changes", [{"exit": "harness_error"}, {"exit": "rate_limited"}, {"given_back": "an outage"}]
)
def test_a_run_that_says_nothing_about_the_agent_is_not_graded(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, changes: dict[str, Any]
) -> None:
    monkeypatch.setattr(grading, "grade", lambda *args: pytest.fail("this is no result"))
    run, folder = kept(**changes)
    assert look(run, setup) == run
    assert not (folder / "grading.json").exists()


def test_a_run_that_our_grader_cannot_judge_is_a_fault_of_ours(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    def grade(*args: Any) -> Grading:
        raise HarnessVoid("workspace-differs")

    monkeypatch.setattr(grading, "grade", grade)
    run, folder = kept(exit="timeout", timed_out=True)
    changed = look(run, setup)
    assert (changed.exit, changed.timed_out) == ("harness_error", True)
    assert changed.harness_reason == "not_graded: workspace-differs, after the run ended timeout"
    assert read(folder) == changed and not (folder / "grading.json").exists()


@pytest.mark.parametrize(
    "error",
    [
        HarnessVoid("test-container"),
        RuntimeError("could not remove the volume"),
        OSError("no docker"),
        subprocess.TimeoutExpired("docker", 300),
        ValueError("a mistake in the grader"),
    ],
)
def test_when_it_cannot_be_graded_now_the_run_is_left_for_later(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    def grade(*args: Any) -> Grading:
        raise error

    monkeypatch.setattr(grading, "grade", grade)
    run, folder = kept()
    with pytest.raises(Trouble):
        look(run, setup)
    assert read(folder) == run and not (folder / "grading.json").exists()


def test_a_key_in_a_grading_stops_everything_before_it_is_written(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    hits = [GateHit(gate="web_use", evidence=f"curl -H 'Bearer {KEY}'")]
    held = result(verdict="not_solved", gates=hits, failure_mode="gate_fail")
    monkeypatch.setattr(grading, "grade", lambda *args: held)
    run, folder = kept()
    stopped: list[bool] = []
    look(run, setup, lambda: stopped.append((folder / "grading.json").exists()))
    assert stopped == [False]
    written = (folder / "grading.json").read_text()
    assert KEY not in written and "Bearer" in written
    assert Grading.model_validate_json(written).verdict == "not_solved"


def test_what_only_looks_like_a_key_is_redacted_and_stops_nothing(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An agent could write such a text on purpose, to stop the campaign."""
    from tests.unit.tokens import FAKE_OAUTH

    held = result(verdict="unread", review=[f"a file {FAKE_OAUTH}"], failure_mode="unread")
    monkeypatch.setattr(grading, "grade", lambda *args: held)
    run, folder = kept()
    look(run, setup, lambda: pytest.fail("no key of ours"))
    written = (folder / "grading.json").read_text()
    assert FAKE_OAUTH not in written and Grading.model_validate_json(written).verdict == "unread"
