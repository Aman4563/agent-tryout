"""Looks at everything that a campaign needs, before it is started for days. A check that fails
does not hide the others, unless they can't be made without it. None asks the model anything, and
none shows the key."""

from __future__ import annotations

import math
import secrets
import sys
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from functools import partial
from typing import Literal

from tryout import config, freeze
from tryout.agents import opencode
from tryout.campaign import clock, machine, manifest, words
from tryout.campaign.lock import holder
from tryout.campaign.loop import MARGIN, check_results
from tryout.campaign.setup import Setup, check_scanner, keys, load
from tryout.queue import db
from tryout.queue.db import LaneStatus
from tryout.queue.governor import load_limits
from tryout.sandbox import allowance, docker, leftovers
from tryout.sandbox.container import RELAY_URL, AgentSandbox, RelaySetup
from tryout.sandbox.relay import HOST
from tryout.secrets.cloudflare import Credential

DISK_GB = 25
Mark = Literal["ok", "warning", "wrong"]


@dataclass(frozen=True)
class Check:
    name: str
    mark: Mark
    said: str


class _Warning(Exception):
    """Worth knowing, and no reason not to start."""


def doctor(campaign_id: str) -> list[Check]:
    found: list[Check] = []

    def look(name: str, at: Callable[[], str]) -> bool:
        mark: Mark = "wrong"
        try:
            mark, said = "ok", at()
        except _Warning as warning:
            mark, said = "warning", str(warning)
        except Exception as error:
            said = str(error) or type(error).__name__
        found.append(Check(name, mark, said))
        return mark == "ok"

    setup = None
    try:
        setup = load(campaign_id)
        found.append(Check("campaign", "ok", _campaign(setup)))
    except Exception as error:
        found.append(Check("campaign", "wrong", str(error) or type(error).__name__))
    look("this tool", _tool)
    look("secret scanner", _gitleaks)
    look("disk", _disk)
    look("other runners", _others)
    look("results", partial(_results, campaign_id))
    if setup is not None and _hosted(setup):
        look("key", partial(_key, setup))
        look("network", _network)
        look("allowance", partial(_allowance, setup))
    if setup is not None:
        look("agent", partial(_agents, setup))
    docker_there = look("Docker", _docker)
    if docker_there and setup is not None and look("task images", partial(_images, setup)):
        look("as it began", partial(_as_it_began, setup))
        left = [
            image for task, image in manifest.images(setup).items() if task not in freeze.dropped()
        ]
        if left:  # with no task left, no agent gets a container
            look("sandbox", partial(_sandbox, left[0]))
    look("power", _power)
    look("notices", _notices)
    return found


def next_step(campaign_id: str) -> str:
    """What there is to do now that nothing is wrong."""
    who, lanes = holder(), _lanes(campaign_id)
    run = f"uv run tryout run {campaign_id}"
    if who is not None and who.campaign == campaign_id:
        return (
            "The campaign is at work, and there is nothing to do. "
            f"`uv run tryout status {campaign_id}` says how far it is."
        )
    if who is not None:
        return (
            f"Campaign {who.campaign} is at work, and there can be only one at a time. Start this "
            f"one when it has ended, with `{run}`."
        )
    open_ = [lane for lane in lanes if lane.done + lane.dropped < lane.total]
    if lanes and not open_:
        return (
            "The campaign is finished. Build its report with `uv run tryout report --campaign "
            f"{campaign_id}`."
        )
    if stops := [lane.reason or "" for lane in open_ if lane.state == "halted"]:
        return f"The campaign waits for you. {words.stopped(stops[0], campaign_id)}"
    return f"Ready. {'Go on' if lanes else 'Start it'} with `{run}`."


def _lanes(campaign_id: str) -> list[LaneStatus]:
    path = config.QUEUE_DIR / f"{campaign_id}.sqlite"
    if not path.is_file():
        return []
    with closing(db.init_db(path)) as conn:
        return db.lane_status(conn)


def _hosted(setup: Setup) -> bool:
    return any(not agent.adapter.synthetic for agent in setup.agents.values())


def _campaign(setup: Setup) -> str:
    c = setup.campaign
    said = f"{words.count(len(c.task_ids), 'task')}, {words.count(len(c.configs), 'agent')}, "
    runs = len(c.task_ids) * len(c.configs) * c.samples
    said += f"{words.count(c.samples, 'pass', 'passes')}: {words.count(runs, 'job')}."
    return f"{said} The tasks are as they were frozen." if _hosted(setup) else said


def _tool() -> str:
    if not config.tool_inputs_clean():
        raise RuntimeError(
            f"There are changes that are not committed, in {', '.join(config.TOOL_INPUTS)}. A "
            "campaign starts only from what is committed."
        )
    return "Everything that belongs to it is committed."


def _gitleaks() -> str:
    check_scanner()
    return "gitleaks is there."


def _disk() -> str:
    free = machine.disk_free_gb()
    said = (
        f"{math.floor(free * 10) / 10:g} GB are free. It takes {DISK_GB} GB to start, so that a "
        f"run has room above the {machine.FULL_GB:g} GB at which it is ended. The runner begins "
        f"no run with less than {load_limits().disk_floor_gb:g} GB free."
    )
    if free < DISK_GB:
        raise RuntimeError(f"{said} Make room.")
    return said


def _others() -> str:
    if who := holder():
        raise _Warning(
            f"Campaign {who.campaign} has been at work since {words.when(who.since)}. A second "
            "runner is refused as long as it is."
        )
    return "None is at work."


def _results(campaign_id: str) -> str:
    check_results(campaign_id)
    return "Every finished run is in its folder."


def _key(setup: Setup) -> str:
    keys(setup)
    return f"The one for {opencode.ENDPOINT} is stored. Whether it still works shows the first run."


def _network() -> str:
    if not machine.network_answers():
        raise RuntimeError("The model's service cannot be reached.")
    return "The model's service can be reached."


def _allowance(setup: Setup) -> str:
    now = clock.now()
    left, cost = allowance.left(now), max_cost(setup)
    said = f"{left:.0f} of the day's {allowance.NEURONS_A_DAY} units are left"
    if left < cost:
        again = words.when(allowance.next_reset(now) + MARGIN)
        raise _Warning(f"{said}, too few for a run. The first one starts at {again}.")
    return f"{said}, and a run takes {cost:.0f} at most."


def max_cost(setup: Setup) -> float:
    """What a run may take of the day's allowance, of the agent that may take most."""
    limits = [agent.cfg.limits for agent in setup.agents.values() if not agent.adapter.synthetic]
    return max(
        (allowance.neurons(x.budget_input, x.budget_output) for x in limits if x), default=0.0
    )


def _agents(setup: Setup) -> str:
    named = {}
    for agent in setup.agents.values():
        agent.adapter.cli_path()  # downloads it if it has to, and compares its hash
        named[agent.adapter.name] = agent.adapter.decision().version
    return ", ".join(f"{name} {version}" for name, version in named.items()) + ", as pinned."


def _docker() -> str:
    if not machine.docker_answers():
        raise RuntimeError("It does not answer. Start Docker Desktop.")
    has = manifest.engine()
    return (
        f"It has {has['processors']} processors and {has['memory_bytes'] / 1e9:.1f} GB of memory."
    )


def _images(setup: Setup) -> str:
    images = words.count(len(set(manifest.images(setup)) - freeze.dropped()), "image")
    return f"{images}, the same that the tasks were checked in."


def _as_it_began(setup: Setup) -> str:
    began = manifest.read(setup.campaign.id)
    if began is None:
        return "It has not begun. The first run writes down what there is now, and holds to it."
    manifest.check(setup, began, manifest.now(setup, manifest.images(setup)))
    return "Nothing has changed since the campaign began."


# The status of each answer, and 000 where none comes. curl is in every image that agents get.
_ASK = """
ask() { curl -s -o /dev/null -m 5 -w '%{http_code} ' "$@" || :; }
ask --noproxy '*' "$1"
ask --noproxy '*' https://1.1.1.1/
ask --noproxy '*' "$2"
ask "$2"
"""


def _sandbox(image: str) -> str:
    """An agent that is to have a relay reaches that, and none reaches anything else."""
    with_, without = _asked(image, relay=True), _asked(image, relay=False)
    if with_[0] != 404:  # the relay's own answer to a question that it does not pass on
        raise RuntimeError("The relay does not answer. No agent could reach its model.")
    if any(with_[1:]) or any(without):
        raise RuntimeError(
            "A container reached the internet, or a relay that is not its own. No agent may run "
            "like this."
        )
    return "The relay answers, and a container without one reaches nothing."


def _asked(image: str, *, relay: bool) -> tuple[int, ...]:
    """What a container as agents get it can reach: the relay, an address, a name, and that name
    through the proxy. It is removed again."""
    name = f"doctor-{secrets.token_hex(6)}"
    made_up = Credential("0" * 32, "made-up")
    setup = RelaySetup(made_up, opencode.MODEL, opencode.LIMITS["small"], 60) if relay else None
    volume = f"tryout-ws-{name}"
    box = AgentSandbox(
        run_id=name, image=image, cli_path=None, cli_mount="", volume=volume, allow=frozenset(),
        egress_mode="enforce", egress="connect", env={}, secret_env={}, relay=setup,
    )  # fmt: skip
    with leftovers.held(name):
        try:
            docker.volume_create(volume, labels={"tryout.run": name})
            box.start()
            urls = [f"{RELAY_URL}/doctor", f"https://{HOST}/"]
            argv = [*docker.EXEC_AS_AGENT, box.agent, "sh", "-c", _ASK, "_", *urls]
            said = docker.run(argv, timeout=60).stdout
        finally:
            box.stop()
            if left := docker.rm_by_label(name):
                raise RuntimeError(f"These could not be removed again: {', '.join(left)}.")
            leftovers.forget(name)
    return tuple(int(code) for code in said.split())


def _power() -> str:
    if machine.on_battery():
        raise _Warning("The computer runs on its battery. Plug it in for a campaign.")
    return "The computer is plugged in."


def _notices() -> str:
    """One is sent, as macOS may hide them until they are allowed. Nothing tells whether it was
    seen, so this check does not fail."""
    machine.notify("This is a test of the notices of a campaign. Nothing is wrong.")
    if sys.platform != "darwin":
        return "Notices are shown on a Mac alone."
    return (
        "A test notice was sent. If none appeared, allow them in System Settings > Notifications, "
        "for Script Editor."
    )
