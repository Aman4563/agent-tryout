"""The doctor says for everything that a campaign needs whether it is there."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from tests.unit import campaign_world as world
from tests.unit import factories
from tests.unit.campaign_world import ALL, Scene, recorded
from tests.unit.gitutil import commit_all
from tryout import config, store
from tryout.agents import pins
from tryout.campaign import doctor as module
from tryout.campaign import machine, manifest
from tryout.campaign.doctor import Check, doctor, next_step
from tryout.campaign.lock import alone
from tryout.cli import app
from tryout.sandbox import allowance, docker
from tryout.secrets import cloudflare

NAMES = [
    "campaign", "this tool", "secret scanner", "disk", "other runners", "results", "key",
    "network", "allowance", "agent", "Docker", "task images", "as it began", "sandbox", "power",
    "notices",
]  # fmt: skip
OK = (404, 0, 0, 0)  # what a container with a relay gets to see: the relay, and nothing else
NOTHING = (0, 0, 0, 0)
FIRST = ALL[0]


@pytest.fixture
def scene(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Scene:
    found = Scene(tmp_path / "root", tmp_path / "cache", monkeypatch.setattr)
    monkeypatch.setattr(docker, "by_label", lambda run_id: [])
    monkeypatch.setattr(docker, "rm_by_label", lambda run_id: [])
    monkeypatch.setattr(pins, "fetch", lambda name: Path(__file__))
    monkeypatch.setattr(machine, "on_battery", lambda: False)
    monkeypatch.setattr(module, "_asked", lambda image, *, relay: OK if relay else NOTHING)
    world.build(tmp_path / "root", world.HOSTED_CONFIG)
    return found


def looked() -> dict[str, Check]:
    return {check.name: check for check in doctor(world.CAMPAIGN)}


def test_a_computer_that_has_everything(scene: Scene) -> None:
    found = looked()
    assert list(found) == NAMES
    assert {check.mark for check in found.values()} == {"ok"}, found
    assert found["campaign"].said.startswith("2 tasks, 1 agent, 2 passes: 4 jobs.")
    assert "8 processors and 16.0 GB" in found["Docker"].said
    assert "10000 units are left" in found["allowance"].said and "4999" in found["allowance"].said
    # It begins nothing.
    assert manifest.read(world.CAMPAIGN) is None and scene.plans == []


def missing_key(scene: Scene, patch: pytest.MonkeyPatch) -> None:
    def load() -> cloudflare.Credential:
        raise KeyError(cloudflare.NAME)

    patch.setattr(cloudflare, "load", load)


def another_memory(scene: Scene, patch: pytest.MonkeyPatch) -> None:
    scene.run(enqueue_only=True)
    scene.memory = 4_000_000_000


def new_file(scene: Scene, patch: pytest.MonkeyPatch) -> None:
    world.put(config.REPO_ROOT, "src/new.py", "x = 1\n")


def another_image(scene: Scene, patch: pytest.MonkeyPatch) -> None:
    patch.setattr(manifest, "image_for", lambda recipe, sha: "sha256:" + "9" * 64)


def booked(scene: Scene, patch: pytest.MonkeyPatch) -> None:
    from tryout.agents.opencode import LIMITS

    for name in ("one", "two"):
        allowance.book(name, LIMITS["small"])


def answers(*with_: int, without: tuple[int, ...] = NOTHING) -> Callable[..., None]:
    def prepare(scene: Scene, patch: pytest.MonkeyPatch) -> None:
        patch.setattr(module, "_asked", lambda image, *, relay: with_ if relay else without)

    return prepare


def setting(place: Any, name: str, value: Any) -> Callable[..., None]:
    return lambda scene, patch: patch.setattr(place, name, value)


def no_gitleaks(scene: Scene, patch: pytest.MonkeyPatch) -> None:
    real = shutil.which
    patch.setattr(shutil, "which", lambda name: None if name == "gitleaks" else real(name))


def lost_runs(scene: Scene, patch: pytest.MonkeyPatch) -> None:
    scene.run()
    shutil.rmtree(config.REPO_ROOT / "runs")


def wrong_program(scene: Scene, patch: pytest.MonkeyPatch) -> None:
    def fetch(name: str) -> Path:
        raise pins.PinError("the sha256 of the download is not the pinned one")

    patch.setattr(pins, "fetch", fetch)


@pytest.mark.parametrize(
    ("broken", "name", "mark", "said"),
    [
        (new_file, "this tool", "wrong", "not committed"),
        (no_gitleaks, "secret scanner", "wrong", "brew install gitleaks"),
        (setting(machine, "disk_free_gb", lambda: 24.96), "disk", "wrong", "24.9 GB are free"),
        (lost_runs, "results", "wrong", "4 finished runs are missing"),
        (missing_key, "key", "wrong", "uv run tryout secrets cloudflare"),
        (setting(machine, "network_answers", lambda: False), "network", "wrong", "cannot be"),
        (booked, "allowance", "warning", "too few for a run"),
        (wrong_program, "agent", "wrong", "not the pinned one"),
        (another_image, "task images", "wrong", "are not those"),
        (another_memory, "as it began", "wrong", "the memory of Docker"),
        (answers(*NOTHING), "sandbox", "wrong", "relay does not answer"),
        (answers(404, 301, 0, 0), "sandbox", "wrong", "reached the internet"),
        (answers(404, 0, 403, 0), "sandbox", "wrong", "reached the internet"),
        (answers(*OK, without=(0, 0, 0, 404)), "sandbox", "wrong", "reached the internet"),
        (answers(*OK, without=(404, 0, 0, 0)), "sandbox", "wrong", "not its own"),
        (setting(machine, "on_battery", lambda: True), "power", "warning", "Plug it in"),
    ],
)
def test_doctor_reports_each_check(
    scene: Scene,
    monkeypatch: pytest.MonkeyPatch,
    broken: Callable[..., None],
    name: str,
    mark: str,
    said: str,
) -> None:
    broken(scene, monkeypatch)
    found = looked()
    assert found[name].mark == mark and said in found[name].said
    others = {check.name for check in found.values() if check.mark != "ok"} - {name}
    assert others == set()
    if name == "task images":  # nothing can be started without them
        assert {"as it began", "sandbox"}.isdisjoint(found)


def test_without_docker_the_rest_is_still_looked_at(scene: Scene) -> None:
    scene.docker = False
    found = looked()
    assert found["Docker"].mark == "wrong" and "Start Docker" in found["Docker"].said
    assert set(NAMES) - set(found) == {"task images", "as it began", "sandbox"}


def test_a_campaign_that_cannot_be_run_is_the_first_thing_said(scene: Scene) -> None:
    """What needs no campaign is looked at all the same."""
    path = config.REPO_ROOT / "tasks/click/click-1/task.json"
    spec = json.loads(path.read_text())
    path.write_text(json.dumps({**spec, "statement": "another"}))
    scene.docker = False
    first, *others = doctor(world.CAMPAIGN)
    assert (first.name, first.mark) == ("campaign", "wrong")
    assert "frozen task changed: click-1" in first.said
    assert {check.name: check.mark for check in others} == {
        "this tool": "ok", "secret scanner": "ok", "disk": "ok", "other runners": "ok",
        "results": "ok", "Docker": "wrong", "power": "ok", "notices": "ok",
    }  # fmt: skip


def test_a_runner_at_work_is_worth_knowing(scene: Scene) -> None:
    with alone("another"):
        found = looked()["other runners"]
    assert found.mark == "warning" and "another has been at work since" in found.said


def test_the_key_is_never_shown(scene: Scene) -> None:
    said = " ".join(check.said for check in looked().values())
    assert world.HOSTED["api_token"] not in said and world.HOSTED["account_id"] not in said


def test_the_battery_is_asked_for(monkeypatch: pytest.MonkeyPatch) -> None:
    def pmset(text: str) -> Callable[..., Any]:
        return lambda args, **_: subprocess.CompletedProcess(args, 0, text, "")

    for text, on in (("Now drawing from 'Battery Power'", True), ("'AC Power'", False)):
        monkeypatch.setattr(subprocess, "run", pmset(text))
        assert machine.on_battery() is on

    def missing(args: list[str], **_: Any) -> None:
        raise FileNotFoundError(args[0])

    monkeypatch.setattr(subprocess, "run", missing)
    assert machine.on_battery() is None


def test_the_time_it_goes_on_is_the_one_that_the_runner_keeps(scene: Scene) -> None:
    from tryout.campaign import words
    from tryout.campaign.loop import MARGIN

    booked(scene, pytest.MonkeyPatch())
    at = words.when(allowance.next_reset(scene.time.now()) + MARGIN)
    assert at in looked()["allowance"].said
    assert timedelta(minutes=10) > MARGIN and store.list_runs(world.CAMPAIGN) == []


# --- What there is to do now ---


def test_before_the_first_run_and_after_a_stop_it_is_ready(scene: Scene) -> None:
    assert next_step(world.CAMPAIGN) == "Ready. Start it with `uv run tryout run small`."
    assert scene.run(until=scene.time.now() + timedelta(minutes=55)) == "time"
    assert next_step(world.CAMPAIGN) == "Ready. Go on with `uv run tryout run small`."


def test_a_campaign_at_work_is_not_to_be_started(scene: Scene) -> None:
    with alone(world.CAMPAIGN):
        said = next_step(world.CAMPAIGN)
    assert "Ready" not in said and "nothing to do" in said and "tryout status small" in said


def test_beside_another_campaign_this_one_has_to_wait(scene: Scene) -> None:
    with alone("another"):
        said = next_step(world.CAMPAIGN)
    assert "Campaign another is at work" in said and "when it has ended" in said


def test_a_campaign_that_waits_for_a_person_says_what_for(scene: Scene) -> None:
    scene.leaves = {FIRST: recorded("refused-key")}
    assert scene.run() == "stopped"
    said = next_step(world.CAMPAIGN)
    assert "Ready" not in said and "waits for you" in said
    assert "uv run tryout secrets cloudflare" in said and "run small --resume`" in said


def test_a_finished_campaign_has_only_its_report_left(scene: Scene) -> None:
    assert scene.run() == "finished"
    said = next_step(world.CAMPAIGN)
    assert "finished" in said and "uv run tryout report --campaign small" in said


def test_the_finders_files_are_no_change(scene: Scene, monkeypatch: pytest.MonkeyPatch) -> None:
    """It leaves one in every folder that somebody opens."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)  # which may leave them out by itself
    shutil.copy(world.REPO / ".gitignore", config.REPO_ROOT / ".gitignore")
    commit_all(config.REPO_ROOT, "the real list of what git leaves out")
    for folder in ("src", "docker", "recipes"):
        world.put(config.REPO_ROOT, f"{folder}/.DS_Store", "made up")
    assert config.tool_inputs_clean()
    assert looked()["this tool"].mark == "ok"
    assert scene.run() == "finished"


@pytest.mark.parametrize(
    ("platform", "said"),
    [("darwin", "System Settings > Notifications"), ("linux", "on a Mac alone")],
)
def test_one_test_notice_is_sent(
    scene: Scene, monkeypatch: pytest.MonkeyPatch, platform: str, said: str
) -> None:
    """Nobody may ever have seen one here. It is no failed check if nobody answers."""
    monkeypatch.setattr(module.sys, "platform", platform)
    found = looked()["notices"]
    assert len(scene.notices) == 1 and "test" in scene.notices[0]
    assert found.mark == "ok" and said in found.said


@pytest.mark.parametrize("free", [90.0, 8.0])
def test_doctor_says_how_much_is_free_and_how_much_it_takes(scene: Scene, free: float) -> None:
    scene.disk = free
    said = looked()["disk"].said
    assert f"{free:g} GB are free." in said
    assert "25 GB to start" in said and "above the 5 GB" in said and "than 20 GB" in said


@pytest.mark.parametrize("began", [False, True], ids=["before the start", "in the middle"])
def test_an_image_that_is_not_the_one_of_the_check_can_be_got_past(
    scene: Scene, monkeypatch: pytest.MonkeyPatch, began: bool
) -> None:
    """The command that the message names is run, as it stands."""
    made = factories.task
    # A commit for each task, so that each has an image of its own.
    monkeypatch.setattr(
        factories, "task", lambda pr: made(pr).model_copy(update={"base_sha": str(pr) * 40})
    )
    world.build(config.REPO_ROOT, world.HOSTED_CONFIG)
    if began:
        scene.run(until=scene.time.now() + timedelta(minutes=15))
    other = "sha256:" + "9" * 64
    real = manifest.image_for
    monkeypatch.setattr(
        manifest, "image_for", lambda recipe, sha: other if sha == "1" * 40 else real(recipe, sha)
    )
    found = looked()["task images"]
    assert found.mark == "wrong" and "tryout validate" not in found.said
    [command] = re.findall(r"`uv run tryout (freeze [^`]+)`", found.said)
    done = CliRunner().invoke(app, shlex.split(command))
    assert done.exit_code == 0, done.output
    assert {check.mark for check in looked().values()} == {"ok"}
    assert scene.run() == "finished"
    assert {name.partition(".")[0] for name in scene.names()[1 if began else 0 :]} == {"click-2"}
    report = ["report", "--campaign", world.CAMPAIGN, "--out", "report"]
    built = CliRunner().invoke(app, report)
    assert built.exit_code == 0, built.output
    written = "".join(path.read_text() for path in (config.REPO_ROOT / "report").rglob("*.md"))
    assert "its image is gone" in written


@pytest.mark.parametrize("ran", [False, True], ids=["before the start", "in the middle"])
def test_of_no_task_left_it_says_so_and_names_no_drop(
    scene: Scene, monkeypatch: pytest.MonkeyPatch, ran: bool
) -> None:
    if ran:
        scene.run(until=scene.time.now() + timedelta(hours=1))
        assert scene.plans
    monkeypatch.setattr(manifest, "image_for", lambda recipe, sha: "sha256:" + "9" * 64)
    said = looked()["task images"].said
    assert "click-1, click-2" in said and "no task" in said and "--drop" not in said
    commands = re.findall(r"`uv run tryout ([^`]+)`", said)
    assert bool(commands) is ran
    for command in commands:
        done = CliRunner().invoke(app, shlex.split(command))
        assert done.exit_code == 0, done.output
