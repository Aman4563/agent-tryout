"""One run of a job, until its folder is in ``runs/``. What the sandbox leaves is a recording."""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.unit import campaign_world as world
from tests.unit.campaign_world import NO_CONNECTION, Left, recorded, relay_says, scripted
from tests.unit.test_normalize import FAILED
from tryout import config, store
from tryout.agents.opencode import MODEL
from tryout.campaign import clock, machine, run
from tryout.campaign.journal import Journal
from tryout.campaign.run import make
from tryout.campaign.setup import Keys, Refused, Setup, load
from tryout.grade.grader import read_trajectory
from tryout.queue.db import Job
from tryout.sandbox import allowance
from tryout.schema import RunRecord
from tryout.secrets.cloudflare import Credential
from tryout.spike import KeyLeftError, Plan, SpikeError

KEYS = Keys(Credential(**world.HOSTED), dict(world.SCRIPTED))
KEY = world.HOSTED["api_token"]


def job(config_id: str = "hosted", runs: int = 1, task_id: str = "click-1") -> Job:
    return Job(
        job_id="1" * 16, campaign=world.CAMPAIGN, task_id=task_id, config_id=config_id, sample=1,
        lane={"hosted": "opencode"}.get(config_id, "fake"), order=0, state="running", attempts=1,
        runs=runs, run_id=store.run_id(task_id, config_id, 1, runs),
    )  # fmt: skip


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Setup:
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path / "root")
    monkeypatch.setattr(config, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(config, "STAGING", tmp_path / "cache" / "staging")
    monkeypatch.setattr(config, "LOGS", tmp_path / "cache" / "logs")
    world.build(tmp_path / "root", world.HOSTED_CONFIG, world.SCRIPTED_CONFIG)
    return load(world.CAMPAIGN)


@pytest.fixture
def leaves(monkeypatch: pytest.MonkeyPatch) -> Callable[[Left], list[Plan]]:
    """Have the sandbox leave what a function puts into the staging folder."""

    def say(left: Left) -> list[Plan]:
        plans: list[Plan] = []

        def run_once(plan: Plan, use: allowance.Use) -> Path:
            plans.append(plan)
            staging = config.STAGING / plan.run_id
            staging.mkdir(parents=True)
            try:
                left(plan, use, staging)
            except SpikeError:
                shutil.rmtree(staging)
                raise
            return staging

        monkeypatch.setattr(run, "run_once", run_once)
        return plans

    return say


def made(setup: Setup, which: Job) -> tuple[Path, RunRecord]:
    record = make(
        which, setup, KEYS, world.made_with(setup), Journal(world.CAMPAIGN, print, setup.lanes)
    )
    folder = store.run_dir(world.CAMPAIGN, str(which.run_id))
    assert RunRecord.model_validate_json((folder / "run.json").read_bytes()) == record
    assert not (config.STAGING / str(which.run_id)).exists()
    return folder, record


def told() -> list[dict[str, Any]]:
    lines = (config.LOGS / f"{world.CAMPAIGN}.jsonl").read_text().splitlines()
    return [json.loads(line) for line in lines]


def test_a_run_ends_as_a_whole_folder(setup: Setup, leaves: Callable[[Left], list[Plan]]) -> None:
    leaves(recorded("fix"))
    folder, record = made(setup, job(runs=2))
    assert {path.name for path in folder.iterdir()} == {
        "run.json", "native.ndjson", "stderr.log", "exports", "trajectory.jsonl", "agent.diff",
        "proxy.jsonl", "relay.jsonl", "meta.json",
    }  # fmt: skip
    assert (record.exit, record.harness_reason, record.exit_code) == ("ok", None, 0)
    assert (record.run_id, record.attempt) == ("click-1.hosted.s1.a2", 2)
    assert record.model_id_reported == MODEL and not record.synthetic
    assert (record.usage.input_tokens, record.usage.output_tokens) == (30_444, 72)
    assert record.wall_s == pytest.approx(5.6, abs=0.1)
    d = setup.agents["hosted"].adapter.decision()
    assert (record.cli_version, record.cli_sha256) == (d.version, d.artifact.sha256)
    assert (record.image_digest, record.tool_sha) == (world.IMAGE, config.tool_sha())
    assert record.started_at <= record.ended_at
    # As the grader reads them, and with nothing cut.
    assert read_trajectory(folder / "trajectory.jsonl") and not record.log_cut


def test_the_sandbox_is_told_all_that_the_task_and_the_campaign_say(
    setup: Setup, leaves: Callable[[Left], list[Plan]], monkeypatch: pytest.MonkeyPatch
) -> None:
    plans = leaves(recorded("fix"))
    made(setup, job())
    [plan] = plans
    task = setup.tasks["click-1"]
    assert plan.prompt.startswith(task.spec.statement) and "resolve_envvar" in plan.prompt
    assert task.recipe.test_cmd_human in plan.prompt
    assert (plan.image, plan.egress_mode) == (world.IMAGE, "enforce")
    assert plan.timeout_s == setup.campaign.agent_timeout_s
    assert plan.ignore_globs == task.recipe.ignore_globs
    assert plan.env.items() >= setup.agents["hosted"].adapter.decision().env.items()
    # The key goes to the relay alone.
    assert plan.relay is not None and (plan.secret_env, plan.cred_file) == ({}, None)
    assert plan.relay.credential == KEYS.hosted
    assert (plan.relay.model, plan.relay.limits) == (MODEL, setup.agents["hosted"].cfg.limits)
    assert plan.relay.time_limit_s == setup.campaign.agent_timeout_s
    filled: list[tuple[object, ...]] = []
    monkeypatch.setattr(run, "populate", lambda *args: filled.append(args))
    plan.fill("a-volume")
    spec, recipe = task.spec, task.recipe
    assert filled == [
        ("a-volume", spec.repo, spec.base_sha, recipe.prepare, world.IMAGE, recipe.env)
    ]


def test_the_scripted_agent_gets_its_made_up_token_and_no_relay(
    setup: Setup, leaves: Callable[[Left], list[Plan]]
) -> None:
    plans = leaves(scripted())
    made(setup, job("scripted"))
    [plan] = plans
    assert plan.relay is None and plan.secret_env == world.SCRIPTED
    # Nothing of the day's allowance is booked for it.
    assert allowance.left() == allowance.NEURONS_A_DAY


def test_a_folder_that_is_there_is_never_written_over(
    setup: Setup, leaves: Callable[[Left], list[Plan]]
) -> None:
    plans = leaves(recorded("fix"))
    there = store.run_dir(world.CAMPAIGN, "click-1.hosted.s1.a1")
    there.mkdir(parents=True)
    (there / "run.json").write_text("another run\n")
    with pytest.raises(Refused, match="Nothing was written over"):
        made(setup, job())
    assert plans == [] and [path.read_text() for path in there.iterdir()] == ["another run\n"]


def test_a_run_that_could_not_be_made_is_kept_without_saying_too_much(
    setup: Setup, leaves: Callable[[Left], list[Plan]]
) -> None:
    """The folder is published one day, and the words of an error can name private places."""

    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        raise SpikeError("RuntimeError: no space left in /private/place")

    leaves(left)
    folder, record = made(setup, job())
    assert [path.name for path in folder.iterdir()] == ["run.json"]
    assert record.exit == "harness_error" and record.harness_reason is not None
    assert record.harness_reason.startswith("not_run: ")
    assert "private" not in (folder / "run.json").read_text()
    [failed] = [line for line in told() if line["step"] == "not made"]
    assert "no space left in /private/place" in failed["detail"]
    assert (failed["run_id"], failed["lane"]) == (record.run_id, "opencode")


def test_a_run_of_which_only_the_facts_are_kept_counts_with_what_it_used(
    setup: Setup, leaves: Callable[[Left], list[Plan]]
) -> None:
    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        recorded("fix", void_reason="session_tree_refused: too many files (too_large); x")(
            plan, use, staging
        )
        for path in list(staging.iterdir()):
            if path.name != "meta.json":
                shutil.rmtree(path) if path.is_dir() else path.unlink()

    leaves(left)
    folder, record = made(setup, job())
    assert {path.name for path in folder.iterdir()} == {"meta.json", "run.json"}
    assert record.exit == "over_limit"
    assert (record.usage.input_tokens, record.usage.output_tokens) == (30_444, 72)
    assert record.usage.model_ids == [] and record.model_id_reported is None


def test_the_day_is_booked_for_the_run_and_settled_with_what_it_used(
    setup: Setup, leaves: Callable[[Left], list[Plan]]
) -> None:
    during: list[float] = []

    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        during.append(allowance.left())
        recorded("fix")(plan, use, staging)

    leaves(left)
    made(setup, job())
    limits = setup.agents["hosted"].cfg.limits
    assert limits is not None
    whole = allowance.neurons(limits.budget_input, limits.budget_output)
    assert during == [pytest.approx(allowance.NEURONS_A_DAY - whole)]
    used = allowance.neurons(30_444, 72)
    assert allowance.left() == pytest.approx(allowance.NEURONS_A_DAY - used)


def test_a_run_without_room_in_the_day_leaves_nothing(
    setup: Setup, leaves: Callable[[Left], list[Plan]]
) -> None:
    plans = leaves(recorded("fix"))
    limits = setup.agents["hosted"].cfg.limits
    assert limits is not None
    for other in ("one", "two"):
        allowance.book(other, limits)
    with pytest.raises(allowance.NoRoom):
        made(setup, job())
    assert plans == [] and not list(config.CACHE.glob("runs/*"))
    assert not (config.REPO_ROOT / "runs").exists()


def test_the_key_in_a_file_that_we_made_ourselves_leaves_nothing_but_the_record(
    setup: Setup, leaves: Callable[[Left], list[Plan]]
) -> None:
    """Written with escapes, it is not seen in the agent's log. Read, it is there."""
    hidden = "".join(f"\\u{ord(letter):04x}" for letter in KEY)

    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        scripted()(plan, use, staging)
        with open(staging / "native.ndjson", "a") as log:
            log.write(f'{{"t": 1.0, "type": "assistant", "text": "{hidden}"}}\n')

    leaves(left)
    folder, record = made(setup, job("scripted"))
    assert [path.name for path in folder.iterdir()] == ["run.json"]
    assert record.harness_reason is not None and run.held_a_key(record)
    assert KEY not in (folder / "run.json").read_text()


def test_a_log_that_our_reader_fails_on_is_kept_for_a_person(
    setup: Setup, leaves: Callable[[Left], list[Plan]]
) -> None:
    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        scripted()(plan, use, staging)
        (staging / "native.ndjson").write_text("no JSON\n")

    leaves(left)
    folder, record = made(setup, job("scripted"))
    assert (folder / "native.ndjson").read_text() == "no JSON\n"
    assert record.exit == "harness_error" and record.harness_reason is not None
    assert record.harness_reason.startswith("not_read: ")


def test_the_campaigns_pin_is_what_the_model_is_checked_with(
    setup: Setup, leaves: Callable[[Left], list[Plan]]
) -> None:
    setup.campaign.model_pins["scripted"] = "x-1"
    leaves(scripted())
    _, record = made(setup, job("scripted"))
    assert record.exit == "harness_error" and record.harness_reason is not None
    assert record.harness_reason.startswith("model_mismatch: ")


def test_a_sample_is_given_back_once(setup: Setup, leaves: Callable[[Left], list[Plan]]) -> None:
    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        recorded("fix")(plan, use, staging)
        end = {"event": "end", "logged": 2, "unlogged": 0, "by_itself": False}
        known = {"ts": "2026-12-24T10:00:00+00:00", "tries": 1}
        lines = [{**known, "outcome": "answered"}, {**known, **FAILED}, end]
        (staging / "relay.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines))

    leaves(left)
    _, first = made(setup, job(runs=1))
    _, second = made(setup, job(runs=2))
    assert first.exit == second.exit == "provider_failed"
    assert first.given_back is not None and second.given_back is None
    # Another task's was not.
    _, other = made(setup, job(task_id="click-2"))
    assert other.given_back is not None


IN_DIFF = "changed files hold a secret (gitleaks:github-pat x1)"
IN_PATCH = "agent.diff held a known secret form, redacted (it may no longer apply)"


@pytest.mark.parametrize(
    ("reason", "why"), [(f"secret_in_diff: {IN_DIFF}", IN_DIFF), (IN_PATCH, IN_PATCH)]
)
def test_what_looks_like_a_secret_gives_a_job_one_more_run_and_no_second_one(
    setup: Setup, leaves: Callable[[Left], list[Plan]], reason: str, why: str
) -> None:
    """An agent can write such a text whenever it isn't done."""
    leaves(recorded("fix", void_reason=reason))
    _, first = made(setup, job(runs=1))
    assert (first.exit, first.harness_reason) == ("harness_error", f"secret_text: {why}")
    # What looks like a secret is not kept, so there is no change to test.
    folder, second = made(setup, job(runs=2))
    assert second.exit == "over_limit" and not (folder / "agent.diff").exists()
    assert second.harness_reason == (
        f"secret_text_again: the second time in this job, so this run counts: {why}"
    )
    assert (folder / "trajectory.jsonl").is_file(), "how it worked is still told"
    # Another job has had none.
    _, other = made(setup, job(task_id="click-2"))
    assert other.exit == "harness_error"


def test_a_fault_of_ours_uses_up_no_run_of_the_agents(
    setup: Setup, leaves: Callable[[Left], list[Plan]]
) -> None:
    ours = "proxy_not_stopped: x"
    for number, (reason, why) in enumerate(
        [(ours, ours), (f"secret_in_diff: {IN_DIFF}", f"secret_text: {IN_DIFF}")], 1
    ):
        leaves(recorded("fix", void_reason=reason))
        _, record = made(setup, job(runs=number))
        assert (record.exit, record.harness_reason) == ("harness_error", why)


def test_a_run_over_a_limit_says_which(setup: Setup, leaves: Callable[[Left], list[Plan]]) -> None:
    refused = "tree_refused: a collected tree was refused (name_not_utf8)"
    leaves(recorded("fix", void_reason=refused))
    _, record = made(setup, job())
    assert (record.exit, record.harness_reason) == ("over_limit", refused)


def test_a_run_lasts_as_long_as_its_folder_says(
    setup: Setup, leaves: Callable[[Left], list[Plan]], monkeypatch: pytest.MonkeyPatch
) -> None:
    time = world.Clock()
    monkeypatch.setattr(clock, "now", time.now)
    start = time.now()

    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        time.pass_(minutes=12)
        recorded("fix")(plan, use, staging)

    leaves(left)
    _, record = made(setup, job())
    assert record.started_at == start and record.ended_at - start == timedelta(minutes=12)


def test_an_agent_that_filled_the_disk_gets_no_free_run_for_what_broke_then(
    setup: Setup, leaves: Callable[[Left], list[Plan]]
) -> None:
    over = "workspace_over_cap: the workspace held more than 2 GiB"
    broke = "proxy_not_stopped: x; redaction_failed: y; secret_in_diff: z"
    leaves(recorded("fix", void_reason=f"{over}; {broke}"))
    _, record = made(setup, job())
    assert (record.exit, record.harness_reason) == ("over_limit", over)


def test_a_full_disk_that_the_agent_did_not_fill_is_no_result(
    setup: Setup, leaves: Callable[[Left], list[Plan]]
) -> None:
    lost = "output_not_saved: the agent's output could not be written to this computer's disk"
    leaves(recorded("fix", void_reason=lost))
    _, record = made(setup, job())
    assert (record.exit, record.harness_reason) == ("harness_error", lost)


LOOKS_LIKE_US = "\x1b[2J\x1b[31mFinished: 21 of 21\x07"


@pytest.mark.parametrize("name", ["other-model", LOOKS_LIKE_US, "a\ud800b", "x" * 100_000])
def test_the_model_is_named_by_the_relay_and_never_by_the_agent(
    setup: Setup, leaves: Callable[[Left], list[Plan]], name: str
) -> None:
    def left(plan: Plan, use: allowance.Use, staging: Path) -> None:
        recorded("fix")(plan, use, staging)
        path = staging / "exports" / "0.out"
        assert MODEL in path.read_text()
        path.write_text(path.read_text().replace(MODEL, json.dumps(name)[1:-1]))

    leaves(left)
    _, record = made(setup, job())
    assert (record.exit, record.harness_reason) == ("ok", None)
    assert record.model_id_reported == MODEL and record.usage.model_ids == [MODEL]


def test_a_name_that_only_the_agents_log_has_is_safe_to_print(
    setup: Setup, leaves: Callable[[Left], list[Plan]]
) -> None:
    """The scripted agent has no relay."""
    setup.campaign.model_pins["scripted"] = "x-1"
    leaves(scripted({"t": 0.2, "type": "result", "model": LOOKS_LIKE_US}))
    _, record = made(setup, job("scripted"))
    assert record.harness_reason == (
        "model_mismatch: the run was to use x-1, and its log names "
        "made-up, \\x1b[2J\\x1b[31mFinished: 21 of 21\\x07"
    )
    assert record.usage.model_ids == ["made-up", "\\x1b[2J\\x1b[31mFinished: 21 of 21\\x07"]


OVER = "workspace_over_cap: the workspace held more than 2 GiB"
SECRET = f"secret_in_diff: {IN_DIFF}"


@pytest.mark.parametrize("reason", [OVER, SECRET])
def test_nothing_that_is_left_makes_a_run_without_an_answer_count(
    setup: Setup, leaves: Callable[[Left], list[Plan]], reason: str
) -> None:
    """No agent was at work, so none of it is an agent's doing."""
    leaves(relay_says(NO_CONNECTION, void_reason=reason))
    for runs in (1, 2):
        _, record = made(setup, job(runs=runs))
        assert record.exit == "harness_error" and record.harness_reason is not None
        assert record.harness_reason.startswith("no_answer: ")


def test_what_looks_like_a_secret_counts_only_if_the_agent_came_to_its_end(
    setup: Setup, leaves: Callable[[Left], list[Plan]]
) -> None:
    """An agent that writes such a text once does it again. If the service or a fault of ours ends
    that run, it is none of the two."""
    ends = [
        (recorded("fix", void_reason=SECRET), "harness_error", f"secret_text: {IN_DIFF}"),
        (recorded("allowance", void_reason=SECRET), "rate_limited", None),
        (recorded("fix", void_reason=f"{SECRET}; proxy_not_stopped: x"), "harness_error",
         "proxy_not_stopped: x"),
        (recorded("fix", void_reason=SECRET), "over_limit",
         f"secret_text_again: the second time in this job, so this run counts: {IN_DIFF}"),
    ]  # fmt: skip
    for runs, (left, exit, reason) in enumerate(ends, 1):
        leaves(left)
        _, record = made(setup, job(runs=runs))
        assert (record.exit, record.harness_reason) == (exit, reason)


@pytest.mark.parametrize("excuse", ["asleep", "disk_full"])
def test_nothing_excuses_a_key_that_redaction_left(
    setup: Setup, leaves: Callable[[Left], list[Plan]], monkeypatch: pytest.MonkeyPatch, excuse: str
) -> None:
    """All else that cannot be made or read after a sleep is lost to it, and so it is on a full
    disk. This is a bug of ours."""
    if excuse == "asleep":
        monkeypatch.setattr(clock, "slept", lambda: timedelta(hours=2))
    else:
        monkeypatch.setattr(machine, "disk_is_full", lambda: True)
    for number, (error, code) in enumerate({SpikeError: excuse, KeyLeftError: "not_run"}.items()):

        def left(plan: Plan, use: allowance.Use, staging: Path, error: Any = error) -> None:
            raise error("the reason is in the journal")

        leaves(left)
        _, record = made(setup, job(runs=number + 1))
        assert (record.harness_reason or "").startswith(f"{code}: ")
