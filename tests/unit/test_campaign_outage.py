"""The model's service is down, for hours or days, or fails while a run is going on. No such run is
a result, no job is lost to it, and the campaign goes on by itself when the service is back."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest

from tests.unit import campaign_world as world
from tests.unit.campaign_world import (
    ALL,
    ANSWERED,
    BROKEN,
    ERROR,
    NO_BUDGET,
    NO_CONNECTION,
    NO_ROOM,
    NOT_TAKEN,
    SILENT,
    STOPPED,
    Left,
    Scene,
    recorded,
    rejected,
    relay_says,
)
from tryout import config, store
from tryout.agents.opencode import LIMITS
from tryout.sandbox import allowance, docker
from tryout.schema import RunRecord
from tryout.spike import Plan

FIRST = ALL[0]
DOWN = relay_says(*[NO_CONNECTION] * 5, exit=1)
HOUR = timedelta(hours=1)
A_RUN = allowance.neurons(LIMITS["small"].budget_input, LIMITS["small"].budget_output)


def nth(number: int, first: str = FIRST) -> str:
    return first.replace(".a1", f".a{number}")


@pytest.fixture
def scene(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Scene:
    return scene_in(tmp_path, monkeypatch)


def scene_in(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    start: datetime | None = None,
    **changes: Any,
) -> Scene:
    found = Scene(tmp_path / "root", tmp_path / "cache", monkeypatch.setattr, start)
    monkeypatch.setattr(docker, "by_label", lambda run_id: [])
    monkeypatch.setattr(docker, "rm_by_label", lambda run_id: [])
    world.build(tmp_path / "root", world.HOSTED_CONFIG, **changes)
    return found


def down_for(scene: Scene, how_long: timedelta, left: Left = DOWN) -> datetime:
    """The service is down from now on for this long. When it is back."""
    back = scene.time.now() + how_long
    scene.service = lambda: left if scene.time.now() < back else None
    return back


def cut_off(left: Left) -> Left:
    """The relay's log lacks its last line, so nobody knows what else is missing."""

    def cut(plan: Plan, use: allowance.Use, staging: Path) -> None:
        left(plan, use, staging)
        lines = (staging / "relay.jsonl").read_text().splitlines(keepends=True)
        (staging / "relay.jsonl").write_text("".join(lines[:-1]))

    return cut


def runs() -> list[RunRecord]:
    return sorted(store.list_runs(world.CAMPAIGN), key=lambda run: run.started_at)


def record(run_id: str) -> RunRecord:
    folder = store.run_dir(world.CAMPAIGN, run_id)
    return RunRecord.model_validate_json((folder / "run.json").read_bytes())


def code(run: RunRecord) -> str:
    return (run.harness_reason or "").partition(": ")[0]


# --- Whatever it lasts, it takes no job ---


@pytest.mark.parametrize("hours", [3, 24, 100])
def test_after_an_outage_every_job_has_a_result_that_the_model_gave(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hours: int
) -> None:
    scene = scene_in(tmp_path, monkeypatch, samples=10)
    back = down_for(scene, timedelta(hours=hours))
    assert scene.run() == "finished"
    assert len(scene.jobs()) == 20 and set(scene.jobs().values()) == {"done"}
    unanswered = [run for run in runs() if code(run) == "no_answer"]
    assert unanswered == [run for run in runs() if run.started_at < back] != []
    # Only what the model did was graded, each job once.
    assert len(scene.graded) == 20 and not {run.run_id for run in unanswered} & set(scene.graded)


def test_it_asks_again_after_half_an_hour_and_then_less_and_less_often(scene: Scene) -> None:
    down_for(scene, timedelta(hours=30))
    scene.run()
    # Whichever job's run it is: after three of one job, the next one is another's.
    waited = [(later.started_at - run.ended_at) / HOUR for run, later in pairwise(runs())]
    assert waited[:8] == [0.5, 1, 2, 4, 6, 6, 6, 6]


def test_an_answer_starts_the_count_again(scene: Scene) -> None:
    scene.leaves = {FIRST: DOWN, nth(2): DOWN, ALL[1]: DOWN}
    assert scene.run() == "finished"
    second = nth(2, ALL[1])
    assert record(second).started_at - record(ALL[1]).ended_at == HOUR / 2


def test_a_fault_of_ours_in_between_starts_it_again_only_if_the_model_had_answered(
    scene: Scene,
) -> None:
    reason = "proxy_not_stopped: x"
    scene.leaves = {
        FIRST: DOWN,
        nth(2): relay_says(ANSWERED, void_reason=reason),
        nth(3): DOWN,
        # The first job's fourth run would come after the other jobs.
        ALL[1]: cut_off(recorded("fix", void_reason="relay_log_incomplete: x")),
        nth(2, ALL[1]): DOWN,
    }
    assert scene.run() == "finished"
    assert record(ALL[1]).started_at - record(nth(3)).ended_at == HOUR / 2
    # Of a log that is not whole there is no telling, so it changes nothing.
    assert record(nth(3, ALL[1])).started_at - record(nth(2, ALL[1])).ended_at == HOUR


# --- What counts as no answer ---

SHAPES: dict[str, Left] = {
    "no connection": DOWN,
    "until its time was up": relay_says(*[NO_CONNECTION] * 40, exit=143, timed_out=True),
    "errors until the budget was used up": relay_says(*[ERROR] * 24, NO_BUDGET, exit=1),
    "replies that break off": relay_says(*[BROKEN] * 3, NO_BUDGET, exit=1),
    "silence": relay_says(SILENT, SILENT, STOPPED, exit=143, timed_out=True),
    "it ended well all the same": relay_says(ERROR, exit=0),
    "it used up its memory": relay_says(ERROR, exit=137, oom=True),
    "it wrote too much": relay_says(ERROR, void_reason="agent stdout went over its cap"),
}


@pytest.mark.parametrize("left", SHAPES.values(), ids=SHAPES)
def test_without_an_answer_a_job_goes_back_as_it_was(scene: Scene, left: Left) -> None:
    scene.leaves = {FIRST: left}
    assert scene.run() == "finished"
    first, second = record(FIRST), record(nth(2))
    assert (first.exit, code(first), first.given_back) == ("harness_error", "no_answer", None)
    assert FIRST not in scene.graded and second.exit == "ok"
    assert second.started_at - first.ended_at == HOUR / 2
    assert scene.told("After 10 min", "the model's service gave no answer")
    assert "goes on by itself" in scene.told("The model's service gives no answer")
    page = config.REPO_ROOT / "campaigns" / world.CAMPAIGN / "days" / "2026-12-24.md"
    assert f"| {FIRST} | the model's service gave no answer |" in page.read_text()


def test_a_service_that_has_no_room_from_the_first_request_on_is_the_same(scene: Scene) -> None:
    scene.leaves = {FIRST: relay_says(NO_ROOM, exit=1), nth(2): relay_says(NO_ROOM, exit=1),
                    nth(3): relay_says({**NO_ROOM, "retry_after_s": 3 * 3600}, exit=1)}  # fmt: skip
    assert scene.run() == "finished"
    assert [record(nth(n)).exit for n in (1, 2, 3)] == ["rate_limited"] * 3
    # The run after its third is another job's.
    waited = [later.started_at - run.ended_at for run, later in pairwise(runs()[:4])]
    # Where it says itself when it has room again, that counts.
    assert waited == [HOUR / 2, HOUR, 3 * HOUR]


def test_so_does_one_that_the_service_ended_later_however_often(scene: Scene) -> None:
    """The model had begun to answer, and an agent that gets no further has not failed at its task.
    Graded, it would be blamed for the service."""
    broke_down = relay_says(ANSWERED, ERROR, exit=1)
    scene.leaves = {FIRST: DOWN} | {nth(n): broke_down for n in (2, 3, 4, 5)}
    assert scene.run() == "finished"
    cut_off = [record(nth(n)) for n in (2, 3, 4, 5)]
    assert all(run.exit == "provider_failed" and run.given_back is not None for run in cut_off)
    assert scene.graded == [*ALL[1:], nth(6)]  # after three runs, the others came first
    # It gets the same time to pass after each of them.
    waited = [later.started_at - run.ended_at for run, later in pairwise(runs()) if run.given_back]
    assert waited == [HOUR / 2] * 4


@pytest.mark.parametrize(
    "left",
    [DOWN, recorded("no-room"), relay_says(ANSWERED, ERROR, exit=1)],
    ids=["no answer", "no room", "it failed later"],
)
def test_it_is_none_of_the_runs_that_a_job_can_have(scene: Scene, left: Left) -> None:
    """Those are ten, and here are fourteen that the service ended and nine by a fault of ours."""
    ours = recorded("fix", void_reason="proxy_not_stopped: x")
    names = [nth(n) for n in range(1, 24)]
    scene.leaves = dict.fromkeys(names, left) | dict.fromkeys(names[14:], ours)
    # A person looks at every third fault of ours in a row.
    assert [scene.run(resume=True) for _ in range(4)] == ["stopped"] * 3 + ["finished"]
    assert scene.jobs()[nth(24)] == "done" and record(nth(24)).exit == "ok"


def test_a_queue_that_is_lost_in_an_outage_does_not_give_the_job_up(scene: Scene) -> None:
    """Made again from the folders, it counts twelve runs of the job."""
    down_for(scene, timedelta(hours=60))
    scene.run(until=scene.time.now() + timedelta(hours=54))
    assert len(scene.names()) > 10
    (config.QUEUE_DIR / f"{world.CAMPAIGN}.sqlite").unlink()
    assert scene.run() == "finished"
    assert set(scene.jobs().values()) == {"done"}


def test_an_agent_that_asked_nothing_is_a_fault_of_ours(scene: Scene) -> None:
    """Time would not cure it, so after three in a row a person looks."""
    scene.leaves = {nth(1): relay_says(exit=1), nth(2): relay_says(NOT_TAKEN), nth(3): relay_says()}
    assert scene.run() == "stopped"
    assert {code(record(nth(n))) for n in (1, 2, 3)} == {"not_asked"}
    assert scene.graded == [] and scene.told("3 runs in a row")


def test_an_outage_is_none_of_our_faults_in_a_row_and_does_not_end_the_row(scene: Scene) -> None:
    ours = recorded("fix", void_reason="proxy_not_stopped: x")
    # The first job's fourth run would come after the other jobs, so the row goes on with those.
    scene.leaves = {nth(1): ours, nth(2): DOWN, nth(3): ours, ALL[1]: DOWN, nth(2, ALL[1]): ours}
    assert scene.run() == "stopped" and scene.names()[-1] == nth(2, ALL[1])


# --- The time limit ---


@pytest.mark.parametrize(
    "last",
    [ERROR, NO_CONNECTION, {**NO_ROOM, "outcome": "refused", "reason": "agent-gone"}],
    ids=["errors", "no connection", "no room"],
)
def test_a_run_that_waited_for_the_service_when_its_time_was_up_did_not_use_it_up(
    scene: Scene, last: dict[str, Any]
) -> None:
    """An agent asks again and again, so an outage in the middle of a run mostly ends like this."""
    waited = relay_says(ANSWERED, *[last] * 9, STOPPED, exit=143, timed_out=True)
    scene.leaves = {FIRST: waited, nth(2): waited}
    assert scene.run() == "finished"
    for run in (record(FIRST), record(nth(2))):
        assert run.exit == "provider_failed" and run.timed_out and run.given_back is not None
    assert scene.graded[0] == nth(3)


def test_a_run_whose_model_was_at_work_when_its_time_was_up_used_it_up(scene: Scene) -> None:
    replying = {**STOPPED, "upstream_status": 200, "first_ms": 900}
    scene.leaves = {
        ALL[0]: relay_says(ANSWERED, ERROR, ANSWERED, exit=143, timed_out=True),
        ALL[1]: relay_says(ANSWERED, ERROR, replying, exit=143, timed_out=True),
    }
    assert scene.run() == "finished" and scene.names() == ALL
    assert [record(name).exit for name in ALL[:2]] == ["timeout"] * 2


# --- The service says that the request is wrong ---


@pytest.mark.parametrize("status", [400, 403, 404, 410, 413, 422])
def test_a_first_request_that_is_refused_stops_the_lane_at_once(scene: Scene, status: int) -> None:
    scene.leaves = {FIRST: relay_says(rejected(status), exit=1)}
    assert scene.run() == "stopped"
    assert scene.names() == [FIRST] and code(record(FIRST)) == "service_refused"
    said = scene.told(f"with the status {status}")
    assert "campaigns/small.yaml" in said and "--resume" in said
    assert str(status) in scene.notices[-1]
    # The job is as it was.
    assert scene.jobs()[FIRST] == "retry"
    assert scene.run(resume=True) == "finished" and scene.names()[1] == nth(2)


def test_a_key_that_is_refused_is_told_with_the_services_status(scene: Scene) -> None:
    key = {"outcome": "key", "status": 403, "upstream_status": 403, "upstream_code": 10000}
    scene.leaves = {FIRST: relay_says(key, exit=1)}
    assert scene.run() == "stopped" and scene.names() == [FIRST]
    assert "uv run tryout secrets cloudflare" in scene.told("stored key", "status 403")


def test_a_request_that_is_refused_later_is_the_agents_own(scene: Scene) -> None:
    scene.leaves = {FIRST: relay_says(ANSWERED, rejected(400), exit=1)}
    assert scene.run() == "finished"
    assert record(FIRST).exit == "request_rejected" and FIRST in scene.graded


# --- What it is booked with ---


@pytest.mark.parametrize(
    ("left", "tokens"),
    [
        (relay_says(*[NO_CONNECTION] * 5), (0, 0)),
        # It said itself that it did not do it.
        (relay_says(*[ERROR] * 24, NO_BUDGET), (0, 0)),
        (relay_says(rejected(404)), (0, 0)),
        # It may have worked on these.
        (relay_says(SILENT, ERROR, SILENT), (2 * 30_720, 2 * 8_192)),
        (relay_says(BROKEN, BROKEN, BROKEN, NO_BUDGET), (3 * 30_720, 3 * 8_192)),
        # With an answer, all of the relay's estimates stand.
        (relay_says(ANSWERED, ERROR, BROKEN), (7_424 + 2 * 30_720, 16 + 8_192)),
    ],
    ids=["no connection", "errors", "refused", "silence", "broken off", "with an answer"],
)
def test_only_what_the_service_may_have_counted_is_booked(
    scene: Scene, left: Left, tokens: tuple[int, int]
) -> None:
    scene.leaves = {FIRST: left}
    scene.run(until=scene.time.now() + timedelta(minutes=45))
    used = allowance.neurons(*tokens)
    used += sum(allowance.neurons(30_444, 72) for _ in scene.names()[1:])
    assert allowance.left() == pytest.approx(allowance.NEURONS_A_DAY - used)
    said = [text for text in scene.said if "stay booked" in text]
    without = [text for text in said if f"{allowance.neurons(*tokens):.0f} units" in text]
    assert said == without and len(said) == (code(record(FIRST)) == "no_answer" and tokens[0] > 0)


@pytest.mark.parametrize("name", ["silence", "replies that break off"])
def test_all_that_is_booked_for_an_outage_leaves_room_for_a_whole_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Each attempt may have been counted, and the seven of this day would come to all of it."""
    scene = scene_in(tmp_path, monkeypatch, start=datetime(2026, 12, 24, 0, 10, tzinfo=UTC))
    back = down_for(scene, timedelta(hours=15), SHAPES[name])
    scene.run(until=back + timedelta(hours=7))
    asked = [run for run in runs() if code(run) == "no_answer"]
    begun = runs()[len(asked)]
    assert len(asked) == 6 and begun.exit == "ok"
    # So it began when it was its turn, and not only on the next day.
    assert begun.started_at - asked[-1].ended_at == 6 * HOUR and begun.started_at.day == 24
    used = allowance.neurons(30_444, 72) * (len(runs()) - len(asked))
    assert allowance.left() == pytest.approx(A_RUN - used)


def test_a_run_over_midnight_leaves_room_for_a_whole_one_on_both_days(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is booked on both, and another program books on the new day before it has ended."""
    scene = scene_in(tmp_path, monkeypatch, start=datetime(2026, 12, 24, 23, 55, tzinfo=UTC))
    scene.leaves = {FIRST: relay_says(SILENT, SILENT, SILENT, exit=1)}
    scene.time.later(
        lambda: allowance.book("another", LIMITS["small"], scene.time.now()), minutes=8
    )
    assert scene.run() == "finished"
    first, second = record(FIRST), record(nth(2))
    assert first.started_at.day == 24 and first.ended_at.day == 25 and code(first) == "no_answer"
    # So the next run begins when it is its turn, and not only on the day after.
    assert second.started_at - first.ended_at == HOUR / 2


# --- What the owner hears of it ---


def outage_notices(scene: Scene) -> list[tuple[datetime, str]]:
    told = zip(scene.heard, scene.notices, strict=True)
    return [(at, text) for at, text in told if "answered none" in text]


def test_after_three_in_a_row_there_is_a_notice_and_then_one_a_day(scene: Scene) -> None:
    down_for(scene, timedelta(hours=60))
    scene.run()
    heard = [at for at, _ in outage_notices(scene)]
    assert heard[0] == runs()[2].ended_at
    assert [at.day for at in heard] == [24, 25, 26]


def test_the_notice_says_since_when_and_that_nothing_is_to_be_done(scene: Scene) -> None:
    began = scene.time.now()
    down_for(scene, timedelta(hours=5))
    scene.run()
    [(_, notice)] = outage_notices(scene)
    assert "3 runs" in notice and f"{began.astimezone():%H:%M}" in notice
    assert "by itself" in notice
