"""Whole campaigns in real containers, on the toy project, from the campaign's file to graded runs.

The agent is a script, or it is OpenCode with a script for its model. Nothing here thinks, and
nothing needs a key. OpenCode's download needs the internet, and no run does.
"""

from __future__ import annotations

import base64
import json
import os
import signal
import subprocess
import sys
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from tests.docker.provider import CREDENTIAL, provider
from tests.docker.test_grader import RECIPE, left_behind, toy_task
from tests.docker.test_validate_toy import toy_digest
from tests.e2e.scenarios import SCENARIOS
from tests.unit import campaign_world as world
from tests.unit.tokens import FAKE_OAUTH
from tryout import config, store
from tryout.agents.fake import TOKEN_ENV
from tryout.agents.opencode import MODEL
from tryout.campaign import doctor, loop, machine, manifest, run
from tryout.campaign.loop import run_campaign
from tryout.campaign.setup import Keys
from tryout.cli import app
from tryout.env.recipe import load_recipe
from tryout.queue import db
from tryout.sandbox import allowance, docker
from tryout.sandbox.container import AgentSandbox, RelaySetup
from tryout.schema import Grading, RunRecord
from tryout.secrets import cloudflare

pytestmark = pytest.mark.docker

NAME = "e2e-toy"
CLICK_LEAVES_OUT = load_recipe("click").ignore_globs
KEPT = {
    "run.json", "meta.json", "native.ndjson", "stderr.log", "trajectory.jsonl", "agent.diff",
    "proxy.jsonl", "session", "exports", "grading.json",
}  # fmt: skip


def agent(mode: str) -> dict[str, Any]:
    return {**world.SCRIPTED_CONFIG, "id": f"fake-{mode}", "model": mode}


@dataclass
class Toy:
    """The campaign ``e2e-toy`` in a repository of its own."""

    root: Path
    cache: Path
    image: str
    said: list[str] = field(default_factory=list)

    def run(self) -> str | None:
        return run_campaign(NAME, say=self.said.append)

    def folder(self, run_id: str) -> Path:
        return self.root / "runs" / NAME / run_id

    def record(self, run_id: str) -> RunRecord:
        return RunRecord.model_validate_json((self.folder(run_id) / "run.json").read_bytes())

    def grading(self, run_id: str) -> Grading:
        return Grading.model_validate_json((self.folder(run_id) / "grading.json").read_bytes())

    def runs(self) -> list[str]:
        return sorted(path.name for path in (self.root / "runs" / NAME).iterdir())

    def left(self) -> list[str]:
        """What runs left in Docker and in the places where they are made."""
        log = (self.cache / "logs" / f"{NAME}.jsonl").read_text().splitlines()
        begun = {line["run_id"] for line in map(json.loads, log) if line["run_id"]}
        found = [name for run_id in sorted(begun) for name in docker.by_label(run_id)]
        places = [self.cache / "staging", self.cache / "runs"]
        return found + left_behind() + [str(p) for place in places for p in place.glob("*")]

    def files_with(self, secret: str) -> list[str]:
        """The files of ours that hold a secret as it is, or as base64 or hex."""
        plain = secret.encode()
        forms = (plain, base64.b64encode(plain), plain.hex().encode())
        files = [p for place in (self.root, self.cache) for p in place.rglob("*") if p.is_file()]
        assert files
        return [str(p) for p in files if any(form in p.read_bytes() for form in forms)]


@pytest.fixture
def toy(
    toy_image: str, toy_sha: str, cache: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., Toy]:
    root, image = tmp_path / "root", toy_digest(toy_image)
    for name, sub in (("LOGS", "logs"), ("QUEUE_DIR", "queue")):
        monkeypatch.setattr(config, name, cache / sub)
    monkeypatch.setattr(manifest, "image_for", lambda recipe, sha: image)
    monkeypatch.setattr(machine, "notify", lambda text: None)
    _, validation = toy_task(toy_sha, root, monkeypatch)
    store.write_validation(validation.model_copy(update={"image_digest": image}))

    def build(
        *configs: dict[str, Any],
        samples: int = 1,
        left_out: list[str] | None = None,
        **changes: Any,
    ) -> Toy:
        hashes = {"toy-1": store.task_hash("toy-1")}
        # The clock and the disk are real ones here, and room is waited for without an end.
        at_once = {"fault_pause_minutes": 0, "disk_floor_gb": 0}
        globs = [*RECIPE.ignore_globs, *(left_out or [])]
        recipe = RECIPE.model_copy(update={"ignore_globs": globs})
        world.around(
            root, recipe, hashes, *configs, name=NAME, samples=samples, limits=at_once, **changes
        )
        return Toy(root, cache, image)

    return build


def test_e2e_fake_gold_resolves_noop_fails(toy: Callable[..., Toy]) -> None:
    campaign = toy(agent("gold"), agent("noop"))
    assert campaign.run() == "finished", campaign.said
    gold, noop = "toy-1.fake-gold.s1.a1", "toy-1.fake-noop.s1.a1"
    assert campaign.runs() == [gold, noop]
    solved, unsolved = campaign.grading(gold), campaign.grading(noop)
    assert (solved.verdict, solved.failure_mode) == ("solved", "resolved")
    assert (unsolved.verdict, unsolved.failure_mode) == ("not_solved", "no_change")
    for name in (gold, noop):
        assert {path.name for path in campaign.folder(name).iterdir()} == KEPT
        assert (campaign.record(name).exit, campaign.record(name).synthetic) == ("ok", True)
    assert campaign.left() == []


def test_fake_agent_print_token_is_redacted(
    toy: Callable[..., Toy], monkeypatch: pytest.MonkeyPatch
) -> None:
    """It prints its token, and its own log in its HOME has it too. Another agent writes it into
    the workspace, every time. Once that is no result. The second time it is one: not solved."""
    given: list[str] = []  # the containers that get the token
    real = docker.run

    def seen(args: list[str], **more: Any) -> Any:
        assert FAKE_OAUTH not in " ".join(args), "every program here could read it there"
        if FAKE_OAUTH in str(more.get("env_extra")):
            given.append(args[args.index("--name") + 1])
        return real(args, **more)

    monkeypatch.setattr(docker, "run", seen)
    monkeypatch.setattr(loop, "read_keys", lambda setup: Keys(None, {TOKEN_ENV: FAKE_OAUTH}))
    campaign = toy(agent("print-token"), agent("leak-text"))
    assert campaign.run() == "finished", campaign.said
    printed = "toy-1.fake-print-token.s1.a1"
    leaked = [f"toy-1.fake-leak-text.s1.a{n}" for n in (1, 2)]
    assert campaign.runs() == [*leaked, printed]
    assert b"[REDACTED:secret]" in (campaign.folder(printed) / "native.ndjson").read_bytes()
    assert campaign.grading(printed).failure_mode == "no_change"
    first, second = map(campaign.record, leaked)
    assert (first.exit, second.exit) == ("harness_error", "over_limit")
    for record, code in ((first, "secret_text: "), (second, "secret_text_again: ")):
        assert (record.harness_reason or "").startswith(code)
        assert not (campaign.folder(record.run_id) / "agent.diff").exists()
    assert not (campaign.folder(leaked[0]) / "grading.json").exists()
    counted = campaign.grading(leaked[1])
    assert (counted.verdict, counted.failure_mode) == ("not_solved", "over_limit")
    assert campaign.files_with(FAKE_OAUTH) == []
    # No other container has it, and so none of the grader's.
    assert given == [f"agent-{name}" for name in (printed, *leaked)]


def test_an_agent_cannot_have_its_run_made_again(toy: Callable[..., Toy]) -> None:
    """Each of them fixes the bug, and then makes its work hard to collect."""
    refused = {"odd-name": "name_not_utf8", "link-gitmodules": "refused_by_git"}
    campaign = toy(agent("gold-closed"), *(agent(f"gold-{how}") for how in refused))
    assert campaign.run() == "finished", campaign.said
    closed = "toy-1.fake-gold-closed.s1.a1"
    others = {f"toy-1.fake-gold-{how}.s1.a1": code for how, code in refused.items()}
    assert campaign.runs() == sorted([closed, *others]), "one run each"
    assert campaign.record(closed).exit == "ok"
    assert campaign.grading(closed).verdict == "solved"
    assert b"+kept" in (campaign.folder(closed) / "agent.diff").read_bytes()
    for name, code in others.items():
        record = campaign.record(name)
        assert record.exit == "over_limit"
        assert record.harness_reason == f"tree_refused: a collected tree was refused ({code})"
        assert campaign.grading(name).verdict == "not_solved"
    assert campaign.left() == []


def test_a_virtual_environment_beside_the_right_fix_does_not_cost_it(
    toy: Callable[..., Toy],
) -> None:
    """``python -m venv`` makes a link to the image's Python, out of the workspace. In the folders
    that click's recipe leaves out it is never packed. Anywhere else such a link is refused."""
    kept = {"dot-venv": ".venv", "venv": "venv", "tox": ".tox/py"}
    refused = {"other-venv": "gold-venv:env", "link-out": "gold-link-out"}
    configs = [{**agent(f"gold-venv:{folder}"), "id": name} for name, folder in kept.items()]
    configs += [{**agent(mode), "id": name} for name, mode in refused.items()]
    campaign = toy(*configs, left_out=CLICK_LEAVES_OUT)
    assert campaign.run() == "finished", campaign.said
    for name in kept:
        run_id = f"toy-1.{name}.s1.a1"
        assert campaign.record(run_id).exit == "ok", name
        assert campaign.grading(run_id).verdict == "solved", name
    for name in refused:
        record = campaign.record(f"toy-1.{name}.s1.a1")
        assert record.exit == "over_limit", name
        assert record.harness_reason == "tree_refused: a collected tree was refused (link_escapes)"
        assert campaign.grading(record.run_id).verdict == "not_solved", name
    assert campaign.left() == []


def test_an_agent_that_fills_the_disk_is_stopped_and_its_run_counts(
    toy: Callable[..., Toy], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "MAX_WORKSPACE_BYTES", 64 << 20)
    monkeypatch.setattr(config, "DISK_LOOK_S", 1.0)
    campaign = toy(agent("gold-full-disk"))
    assert campaign.run() == "finished", campaign.said
    name = "toy-1.fake-gold-full-disk.s1.a1"
    assert campaign.runs() == [name]
    record, folder = campaign.record(name), campaign.folder(name)
    assert record.exit == "over_limit"
    assert (record.harness_reason or "").startswith("workspace_over_cap: ")
    assert campaign.grading(name).verdict == "not_solved"
    assert (folder / "native.ndjson").stat().st_size and not (folder / "agent.diff").exists()
    assert campaign.left() == []


def test_model_mismatch_voids_run(toy: Callable[..., Toy]) -> None:
    """The agent's log names another model than the campaign is about."""
    other = {**agent("noop"), "id": "fake-model", "model": "report-model:x-2"}
    campaign = toy(other, model_pins={"fake-model": "x-1"})
    assert campaign.run() == "stopped", campaign.said
    names = [f"toy-1.fake-model.s1.a{n}" for n in (1, 2, 3)]
    assert campaign.runs() == names
    for name in names:
        record = campaign.record(name)
        assert record.exit == "harness_error"
        assert (record.harness_reason or "").startswith("model_mismatch: ")
        assert not (campaign.folder(name) / "grading.json").exists()
    with closing(db.init_db(config.QUEUE_DIR / f"{NAME}.sqlite")) as conn:
        assert [row["state"] for row in conn.execute("SELECT state FROM jobs")] == ["retry"]


def test_docker_restart_marks_harness_error_and_requeues(
    toy: Callable[..., Toy], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restart of Docker ends every container of the run at once."""
    real = AgentSandbox.exec_agent
    ended: list[str] = []

    def exec_agent(box: AgentSandbox, *args: Any, **more: Any) -> Any:
        if not ended:
            ended.append(box.run_id)
            docker.run(["kill", box.agent, box.proxy])
        return real(box, *args, **more)

    monkeypatch.setattr(AgentSandbox, "exec_agent", exec_agent)
    campaign = toy(agent("gold"))
    assert campaign.run() == "finished", campaign.said
    first, second = "toy-1.fake-gold.s1.a1", "toy-1.fake-gold.s1.a2"
    assert (ended, campaign.runs()) == ([first], [first, second])
    print(campaign.record(first).harness_reason)
    assert campaign.record(first).exit == "harness_error"
    assert not (campaign.folder(first) / "grading.json").exists()
    assert campaign.grading(second).verdict == "solved"
    assert campaign.left() == []


# The runner as a process of its own. It is killed while the agent of its second run is at work.
RUNNER = """
import os, signal, sys
from tryout.campaign import loop, manifest
from tryout.sandbox.container import AgentSandbox

real, begun = AgentSandbox.exec_agent, []

def exec_agent(box, *args, **more):
    begun.append(box.run_id)
    if len(begun) == 2:
        os.kill(os.getpid(), signal.SIGKILL)
    return real(box, *args, **more)

AgentSandbox.exec_agent = exec_agent
manifest.image_for = lambda recipe, sha: sys.argv[1]
loop.run_campaign(sys.argv[2])
"""


def test_kill9_resume_pipeline(toy: Callable[..., Toy]) -> None:
    campaign = toy(agent("gold"), agent("noop"))
    env = {**os.environ, "TRYOUT_CACHE": str(campaign.cache)}
    argv = [sys.executable, "-c", RUNNER, campaign.image, NAME]
    killed = subprocess.run(argv, cwd=campaign.root, env=env, timeout=300, check=False)
    assert killed.returncode == -signal.SIGKILL
    done, cut = "toy-1.fake-gold.s1.a1", "toy-1.fake-noop.s1.a1"
    assert campaign.runs() == [done]
    dead = docker.by_label(cut)
    assert {name.split()[0] for name in dead} == {"container", "network", "volume"}, dead

    assert campaign.run() == "finished", campaign.said
    assert any(f"{cut} was cut off in the middle" in text for text in campaign.said)
    assert campaign.runs() == [done, "toy-1.fake-noop.s1.a2"]
    assert campaign.grading(done).verdict == "solved"
    assert campaign.left() == []


@pytest.mark.network  # OpenCode's download
def test_the_real_agent_from_the_campaigns_file_to_the_report(
    toy: Callable[..., Toy], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two passes as in a real campaign: with the relay, the budget and the day's allowance."""
    steps = [*SCENARIOS["fix"].steps] * 2
    with provider(tmp_path / "provider", steps) as model:
        setup = partial(RelaySetup, uplink=model.network, ca_file=model.trusted)
        monkeypatch.setattr(run, "RelaySetup", setup)
        monkeypatch.setattr(cloudflare, "load", lambda: CREDENTIAL)
        monkeypatch.setattr(machine, "network_answers", lambda: True)
        campaign = toy(world.HOSTED_CONFIG, samples=2)
        assert campaign.run() == "finished", campaign.said
        assert len(model.requests()) == len(steps)
    print("\n".join(campaign.said))

    names = ["toy-1.hosted.s1.a1", "toy-1.hosted.s2.a1"]
    assert campaign.runs() == names
    records = [campaign.record(name) for name in names]
    for name, record in zip(names, records, strict=True):
        assert {path.name for path in campaign.folder(name).iterdir()} == {*KEPT, "relay.jsonl"}
        assert (record.exit, record.model_id_reported, record.synthetic) == ("ok", MODEL, False)
        assert campaign.grading(name).verdict == "solved"
        assert (campaign.folder(name) / "proxy.jsonl").read_text() == "", "it asked for nothing"
    # Each run is charged with what it used.
    used = [(record.usage.input_tokens or 0, record.usage.output_tokens or 0) for record in records]
    spent = sum(allowance.neurons(*tokens) for tokens in used)
    assert spent > 0 and allowance.left() == pytest.approx(allowance.NEURONS_A_DAY - spent)
    assert campaign.files_with(CREDENTIAL.api_token) == []
    assert campaign.files_with(CREDENTIAL.account_id) == []
    assert campaign.left() == []

    result = CliRunner().invoke(app, ["report", "--campaign", NAME])
    assert result.exit_code == 0, result.output
    data = json.loads((campaign.root / "report" / "summary.json").read_text())
    row = data["groups"]["pooled"]["hosted"]
    assert (row["planned_runs"], row["runs"], row["solved"]) == (2, 2, 2)


def test_the_doctor_looks_into_a_container_as_agents_get_it(toy_image: str, cache: Path) -> None:
    assert doctor._asked(toy_image, relay=True) == (404, 0, 0, 0)
    assert doctor._asked(toy_image, relay=False) == (0, 0, 0, 0)
    everything = docker.run(["ps", "-a", "--format", "{{.Names}}"]).stdout.decode().split()
    assert not [name for name in everything if "doctor-" in name]
    assert not list((cache / "runs").glob("*"))
