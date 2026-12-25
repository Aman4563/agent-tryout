"""The runner over days: what it does next, what it waits for, and when it wants a person."""

from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.unit import campaign_world as world
from tests.unit.campaign_world import ALL, ANSWERED, ERROR, Left, Scene, recorded, relay_says
from tests.unit.gitutil import commit_all
from tryout import config, store
from tryout.campaign import run as run_module
from tryout.campaign.lock import alone
from tryout.campaign.setup import Refused
from tryout.grade.apply import HarnessVoid
from tryout.sandbox import allowance, docker, leftovers
from tryout.schema import Grading, RunRecord
from tryout.spike import Plan, SpikeError

FIRST = ALL[0]
AGAIN = FIRST.replace(".a1", ".a2")


@pytest.fixture
def scene(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Scene:
    found = Scene(tmp_path / "root", tmp_path / "cache", monkeypatch.setattr)
    # Nothing here starts a container, so there is none to find.
    monkeypatch.setattr(docker, "by_label", lambda run_id: [])
    monkeypatch.setattr(docker, "rm_by_label", lambda run_id: [])
    world.build(tmp_path / "root", world.HOSTED_CONFIG)
    return found


def record(run_id: str) -> RunRecord:
    folder = store.run_dir(world.CAMPAIGN, run_id)
    return RunRecord.model_validate_json((folder / "run.json").read_bytes())


def used(input_tokens: int, output_tokens: int) -> Left:
    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        recorded("fix")(plan, use, staging)
        use.tokens = (input_tokens, output_tokens)

    return left


# --- From the first run to the last ---


def test_every_job_gets_its_result_one_whole_pass_after_the_other(scene: Scene) -> None:
    assert scene.run() == "finished"
    assert scene.names() == scene.graded == ALL
    assert scene.jobs() == dict.fromkeys(ALL, "done")
    assert scene.said[0] == "Campaign small: 0 of 4 jobs have their result."
    end = scene.told("Finished", "4 of 4")
    assert "uv run tryout report --campaign small" in end
    assert len(scene.notices) == 1
    # Another start changes nothing.
    scene.said.clear()
    assert scene.run() == "finished"
    assert scene.names() == ALL and len(scene.graded) == 4
    assert scene.said[0] == "Campaign small: 4 of 4 jobs have their result."


def test_only_to_queue_them_needs_no_key_and_makes_no_run(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tryout.secrets import cloudflare

    monkeypatch.setattr(cloudflare, "load", lambda: pytest.fail("no key is needed"))
    assert scene.run(enqueue_only=True) is None
    assert scene.said == ["enqueued 4"] and scene.plans == []


def test_what_an_agent_ran_into_is_its_result(scene: Scene) -> None:
    scene.leaves = {ALL[0]: recorded("out-of-time"), ALL[1]: recorded("out-of-budget")}
    assert scene.run() == "finished"
    assert scene.names() == ALL
    assert [record(name).exit for name in ALL[:3]] == ["timeout", "out_of_budget", "ok"]


def test_an_agent_that_leaves_what_looks_like_a_secret_twice_gets_no_third_run(
    scene: Scene,
) -> None:
    reason = "secret_in_diff: changed files hold a secret (gitleaks:github-pat x1)"
    scene.leaves = dict.fromkeys([FIRST, AGAIN], recorded("fix", void_reason=reason))
    not_solved = {"verdict": "not_solved", "failure_mode": "over_limit", "p2p_failed": None}
    scene.grades = {AGAIN: lambda run: world.solved(run).model_copy(update=not_solved)}
    assert scene.run() == "finished"
    assert scene.names() == [FIRST, AGAIN, *ALL[1:]]
    assert scene.graded == [AGAIN, *ALL[1:]] and scene.jobs()[AGAIN] == "done"
    scene.told("hold a secret", "this run counts")
    scene.told("the agent left what looks like a secret: changed files hold a secret")
    assert not [text for text in scene.said if "a fault of this tool" in text]


# --- The day's allowance ---


def test_when_the_service_says_the_day_is_used_up_the_run_is_made_again_the_next_day(
    scene: Scene,
) -> None:
    scene.leaves = {ALL[1]: recorded("allowance")}
    began = scene.time.now()
    assert scene.run() == "finished"
    second = ALL[1].replace(".a1", ".a2")
    assert scene.names() == [ALL[0], ALL[1], second, *ALL[2:]]
    assert ALL[1] not in scene.graded and record(ALL[1]).exit == "rate_limited"
    midnight = datetime(2026, 12, 25, tzinfo=UTC)
    assert began < midnight <= record(second).started_at < midnight + timedelta(minutes=10)
    waits = scene.told("allowance is used up")
    assert f"{midnight.astimezone():%B}" in waits and "Ctrl-C" in waits


def test_a_run_that_does_not_fit_in_the_day_waits_for_the_next(scene: Scene) -> None:
    """A run may use half of a day, so two that use all of it leave no room for a third."""
    scene.leaves = dict.fromkeys(ALL, used(750_000, 24_000))
    assert scene.run() == "finished"
    days = [record(name).started_at.day for name in ALL]
    assert days == [24, 24, 25, 25]
    assert scene.names() == ALL, "a run that has no room is not begun"


def test_the_wait_survives_a_restart(scene: Scene) -> None:
    scene.leaves = dict.fromkeys(ALL, used(750_000, 24_000))
    # The owner's own limit ends the first runner while the allowance is used up.
    assert scene.run(until=datetime(2026, 12, 24, 20, 0, tzinfo=UTC)) == "time"
    assert scene.names() == ALL[:2]
    assert "uv run tryout run small" in scene.told("Stopped", "2 of 4")
    scene.time.pass_(hours=1)
    scene.said.clear()
    assert scene.run() == "finished"
    assert record(ALL[2]).started_at.day == 25
    assert scene.told("allowance is used up")


def test_a_wait_ends_by_the_clock_on_the_wall(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While the computer sleeps, a timer stands still, and the time does not."""
    from tryout.campaign import clock

    scene.leaves = {ALL[1]: recorded("allowance")}
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        scene.time.pass_(hours=20)  # its lid was closed

    monkeypatch.setattr(clock, "sleep", sleep)
    assert scene.run() == "finished"
    assert len(slept) == 1 and slept[0] <= 30


# --- Faults of ours, and of the service ---


def test_a_run_that_a_sleep_of_the_computer_ended_is_made_again(scene: Scene) -> None:
    """The relay reached the end of its time while the agent stood still."""
    asleep = recorded("fix", void_reason="relay_ended: the relay reached the end of its time")
    scene.leaves = {FIRST: asleep}
    assert scene.run() == "finished"
    assert scene.names()[:3] == [FIRST, AGAIN, ALL[1]]
    assert record(FIRST).exit == "harness_error" and FIRST not in scene.graded
    assert scene.told("the relay reached the end of its time")
    assert scene.told("the run is made again")


def test_a_relay_that_fails_again_and_again_in_one_job_waits_for_a_person(scene: Scene) -> None:
    dies = recorded("fix", void_reason="relay_log_incomplete: the relay did not stop cleanly")
    scene.leaves = {FIRST.replace(".a1", f".a{n}"): dies for n in (1, 2, 3)}
    assert scene.run() == "stopped"
    assert len(scene.names()) == 3
    assert "--resume" in scene.told("relay", "3 times")
    # It stays so, also after a restart, until the owner says so.
    assert scene.run() == "stopped" and len(scene.names()) == 3
    assert scene.run(resume=True) == "finished"
    assert scene.names()[3] == FIRST.replace(".a1", ".a4")


def test_three_faults_in_a_row_wait_for_a_person(scene: Scene) -> None:
    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        raise SpikeError("RuntimeError: no volume could be made in /private/place")

    scene.leaves = {FIRST.replace(".a1", f".a{n}"): left for n in (1, 2, 3)}
    assert scene.run() == "stopped"
    said = scene.told("3 runs in a row")
    assert "--resume" in said and str(config.LOGS) in said
    assert "no volume could be made" in (config.LOGS / f"{world.CAMPAIGN}.jsonl").read_text()


def test_a_key_that_is_refused_waits_for_a_person(scene: Scene) -> None:
    scene.leaves = {FIRST: recorded("refused-key")}
    assert scene.run() == "stopped"
    assert scene.names() == [FIRST] and scene.graded == []
    said = scene.told("refuses the stored key")
    assert "uv run tryout secrets cloudflare" in said and "--resume" in said
    assert scene.notices and "key" in scene.notices[-1]
    assert scene.run(resume=True) == "finished"


def test_an_outage_in_the_middle_gives_a_run_back_once_and_some_time_passes_first(
    scene: Scene,
) -> None:
    fails = relay_says(ANSWERED, ERROR)
    scene.leaves = {FIRST: fails, AGAIN: fails}
    assert scene.run() == "finished"
    assert scene.names()[:3] == [FIRST, AGAIN, ALL[1]]
    assert record(AGAIN).started_at - record(FIRST).ended_at >= timedelta(minutes=30)
    # The second time it is graded as it stands.
    assert scene.graded[:2] == [AGAIN, ALL[1]]


def test_a_job_that_never_ends_well_is_given_up(scene: Scene) -> None:
    scene.leaves = {FIRST.replace(".a1", f".a{n}"): recorded("no-room") for n in range(1, 11)}
    assert scene.run() == "finished"
    assert scene.jobs()[FIRST.replace(".a1", ".a10")] == "dropped"
    assert scene.told("click-1", "given up", "10 runs")
    assert "drops.jsonl" in scene.told("Finished", "3 of 4")


# --- The computer ---


def test_docker_and_the_network_are_waited_for(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tryout.campaign import clock

    scene.docker = scene.network = False

    def sleep(seconds: float) -> None:
        scene.time.pass_(seconds=seconds)
        if scene.time.now() > datetime(2026, 12, 24, 9, 30, tzinfo=UTC):
            scene.docker = True
        if scene.time.now() > datetime(2026, 12, 24, 10, 0, tzinfo=UTC):
            scene.network = True

    monkeypatch.setattr(clock, "sleep", sleep)
    assert scene.run() == "finished"
    assert record(FIRST).started_at > datetime(2026, 12, 24, 10, 0, tzinfo=UTC)
    # Said once each, not every half a minute.
    assert scene.told("Docker does not answer") and scene.told("cannot be reached")


def test_without_the_secret_scanner_nothing_is_begun(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each run would end as a fault of ours, and use up the allowance for that."""
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(Refused, match="brew install gitleaks"):
        scene.run()
    assert scene.plans == []


def test_too_little_room_for_the_next_run_needs_room_and_no_other_help(scene: Scene) -> None:
    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        recorded("fix")(plan, use, staging)
        scene.disk = 12.0
        scene.time.later(lambda: setattr(scene, "disk", 20.0), hours=30)

    scene.leaves = {FIRST: left}
    assert scene.run() == "finished"
    # The run that filled it counts, and nothing else began before there was room.
    assert scene.names() == ALL and set(scene.jobs().values()) == {"done"}
    assert record(ALL[1]).started_at - record(FIRST).ended_at == timedelta(hours=30)
    assert scene.told("Too little of the disk is free. Make room until 20 GB are free")
    assert not any("--resume" in text for text in scene.said + scene.notices)


def test_no_run_starts_that_could_not_end_in_time(scene: Scene) -> None:
    """A run may take 40 minutes, says the campaign."""
    start = scene.time.now()
    assert scene.run(until=start + timedelta(minutes=55)) == "time"
    assert scene.names() == ALL[:2]
    assert record(ALL[1]).started_at == start + timedelta(minutes=10)


def test_a_change_of_the_tool_stops_a_campaign_that_runs(scene: Scene) -> None:
    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        recorded("fix")(plan, use, staging)
        world.put(config.REPO_ROOT, "src/tool.py", "VERSION = 2\n")
        commit_all(config.REPO_ROOT, "another version")

    scene.leaves = {FIRST: left}
    with pytest.raises(Refused, match="this tool"):
        scene.run()
    # The run that was going on had begun with the old one, and is whole.
    assert scene.names() == scene.graded == [FIRST]
    scene.leaves = {}
    assert scene.run(amend="a wrong word") == "finished"
    assert scene.told("written down", "this tool")


def test_a_second_runner_is_refused(scene: Scene, monkeypatch: pytest.MonkeyPatch) -> None:
    from tryout.campaign import lock

    monkeypatch.setattr(lock, "_PATIENCE_S", 0.1)
    with alone("another"), pytest.raises(Refused, match="Another runner is at work"):
        scene.run()
    assert scene.plans == []


# --- What an earlier runner left ---


def test_a_run_that_cannot_be_graded_is_graded_later_and_not_made_again(scene: Scene) -> None:
    def fails(run: RunRecord) -> Grading:
        raise HarnessVoid("test-container")

    scene.grades = {FIRST: fails}
    assert scene.run() == "stopped"
    assert scene.graded == [FIRST] * 3 and scene.jobs()[FIRST] == "running"
    assert scene.told("could not be graded", "--resume")
    assert scene.run() == "stopped" and scene.names() == [FIRST], "nor is it made again"
    scene.grades = {}
    assert scene.run(resume=True) == "finished"
    assert scene.names() == ALL


def test_a_grader_that_fails_for_a_moment_needs_no_person(scene: Scene) -> None:
    """Docker may only be starting again: the three tries are a minute apart."""
    began = scene.time.now()
    tried: list[timedelta] = []

    def fails(run: RunRecord) -> Grading:
        tried.append(scene.time.now() - began)
        if len(tried) < 3:
            raise HarnessVoid("test-container")
        return world.solved(run)

    scene.grades = {FIRST: fails}
    assert scene.run() == "finished" and len(scene.notices) == 1
    assert tried == [timedelta(minutes=minutes) for minutes in (10, 11, 12)]


def test_a_queue_that_was_lost_is_made_again_from_the_folders(scene: Scene) -> None:
    scene.leaves = {ALL[1]: recorded("refused-key")}
    assert scene.run() == "stopped"
    shutil.rmtree(config.QUEUE_DIR)
    scene.said.clear()
    # What stopped the campaign is in the last run's folder.
    assert scene.run() == "stopped"
    assert scene.jobs()[ALL[0]] == "done" and scene.jobs()[ALL[1]] == "retry"
    assert scene.told("the queue did not know", "2 runs")
    assert scene.run(resume=True) == "finished"
    assert scene.names() == [ALL[0], ALL[1], ALL[1].replace(".a1", ".a2"), *ALL[2:]]


def test_output_that_no_run_moved_to_its_place_is_deleted(scene: Scene) -> None:
    ours = config.STAGING / "click-1.hosted.s1.a1"
    ours.mkdir(parents=True)
    (ours / "meta.json").write_text("{}")
    other = config.STAGING / "spike-opencode-trivial-1a2b3c"
    other.mkdir()
    (other / "meta.json").write_text("{}")
    scene.run(enqueue_only=True)
    assert ours.exists(), "nothing is removed where nothing is run"
    scene.run()
    assert not ours.exists() and other.exists()
    assert scene.told("unfinished output", FIRST)


# --- Secrets ---


def test_a_key_in_a_grading_stops_everything_and_the_result_stands(scene: Scene) -> None:
    def grading(run: RunRecord) -> Grading:
        from tryout.schema import GateHit

        hits = [GateHit(gate="web_use", evidence=world.HOSTED["api_token"])]
        return world.solved(run).model_copy(
            update={"verdict": "not_solved", "gates": hits, "failure_mode": "gate_fail"}
        )

    scene.grades = {FIRST: grading}
    assert scene.run() == "stopped"
    assert scene.names() == [FIRST] and scene.jobs()[FIRST] == "done"
    assert scene.told("a key", "--resume")
    for path in store.run_dir(world.CAMPAIGN, FIRST).rglob("*"):
        assert path.is_dir() or world.HOSTED["api_token"] not in path.read_text()


def test_a_key_in_what_a_run_left_stops_everything(scene: Scene) -> None:
    hidden = "".join(f"\\u{ord(letter):04x}" for letter in world.HOSTED["api_token"])

    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        recorded("fix")(plan, use, staging)
        path = staging / "exports" / "0.out"
        path.write_text(path.read_text().replace("The sum looks wrong", hidden))

    scene.leaves = {FIRST: left}
    assert scene.run() == "stopped"
    assert run_module.held_a_key(record(FIRST)) and scene.jobs()[FIRST] == "retry"
    assert scene.told("a key", "--resume")


# --- What it writes down ---


def test_every_step_has_a_line_in_the_log(scene: Scene) -> None:
    scene.run()
    lines = [
        json.loads(line)
        for line in (config.LOGS / f"{world.CAMPAIGN}.jsonl").read_text().splitlines()
    ]
    assert all(set(line) == {"ts", "run_id", "lane", "step", "detail"} for line in lines)
    steps = [line["step"] for line in lines if line["run_id"] == FIRST]
    assert steps == ["claimed", "agent starts", "kept", "graded", "closed"]


def test_a_day_has_a_note_of_its_runs(scene: Scene) -> None:
    scene.leaves = {ALL[1]: recorded("allowance")}
    scene.run()
    folder = config.REPO_ROOT / "campaigns" / world.CAMPAIGN / "days"
    assert [path.name for path in sorted(folder.iterdir())] == ["2026-12-24.md", "2026-12-25.md"]
    first = (folder / "2026-12-24.md").read_text()
    assert f"| {ALL[0]} | the agent stopped by itself | solved |" in first and ALL[1] in first
    assert "allowance is used up" in first and ALL[2] not in first
    last = (folder / "2026-12-25.md").read_text()
    assert ALL[3] in last and "4 of 4" in last


def test_the_marker_of_a_dead_run_is_looked_for_before_every_run(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    looked: list[int] = []
    monkeypatch.setattr(leftovers, "sweep", lambda: looked.append(len(scene.plans)))
    scene.run()
    assert set(looked) >= {0, 1, 2, 3}
