"""What a campaign runs with: its file, the tasks, the agents and their keys. All of it is read
and checked before the first run, so that nothing can turn out to be missing on the third day."""

from __future__ import annotations

import json
import re
import secrets
import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path

from pydantic import ValidationError
from yaml import YAMLError

from tryout import config, store
from tryout.agents import opencode
from tryout.agents.base import AgentAdapter, get_adapter, runnable
from tryout.agents.fake import TOKEN_ENV
from tryout.env.recipe import Recipe, load_recipe
from tryout.sandbox import allowance
from tryout.schema import AgentConfig, Campaign, TaskSpec, Validation
from tryout.secrets import cloudflare
from tryout.secrets.keychain import KeychainError
from tryout.secrets.redact import secret_values

_NAME = re.compile(r"[a-z0-9][a-z0-9-]*")  # so that a run's name has one dot between its parts


class Refused(RuntimeError):
    """The campaign is not run as it is. The text says why, and what to do about it."""


@dataclass(frozen=True)
class Task:
    spec: TaskSpec
    validation: Validation
    recipe: Recipe


@dataclass(frozen=True)
class Agent:
    cfg: AgentConfig
    adapter: AgentAdapter

    @property
    def lane(self) -> str:
        """Its runs share a quota with those of every other config of the same agent."""
        return self.cfg.agent


@dataclass(frozen=True)
class Setup:
    campaign: Campaign
    tasks: dict[str, Task]
    agents: dict[str, Agent]  # by config id

    @property
    def lanes(self) -> dict[str, str]:
        return {config_id: agent.lane for config_id, agent in self.agents.items()}


@dataclass(frozen=True)
class Keys:
    hosted: cloudflare.Credential | None = field(repr=False)
    scripted: dict[str, str] = field(repr=False)  # the environment of a scripted agent

    def known(self) -> list[bytes]:
        """What must be in nothing that is kept."""
        blobs = [json.dumps(asdict(self.hosted)).encode()] if self.hosted else []
        blobs += [value.encode() for value in self.scripted.values()]
        return [value for blob in blobs for value in secret_values(blob)]


def load(campaign_id: str) -> Setup:
    """The campaign with everything that its file names, or Refused."""
    campaign = _campaign(campaign_id)
    _check_places()
    agents = {cfg.id: _agent(cfg) for cfg in campaign.configs}
    tasks = {task_id: _task(task_id) for task_id in campaign.task_ids}
    # A scripted agent's runs are never reported, so its tasks may be anything.
    if not all(agent.adapter.synthetic for agent in agents.values()):
        _check_frozen(campaign, sorted({task.spec.slug for task in tasks.values()}))
    return Setup(campaign, tasks, agents)


def _campaign(campaign_id: str) -> Campaign:
    folder = config.REPO_ROOT / "campaigns"
    there = sorted(path.stem for path in folder.glob("*.yaml"))
    if campaign_id not in there:
        raise Refused(
            f"There is no campaign named {campaign_id!r}. "
            + (f"There is: {', '.join(there)}." if there else f"The folder {folder} has none.")
        )
    file = f"campaigns/{campaign_id}.yaml"
    try:
        campaign = store.load_campaign(campaign_id)
    except ValidationError as error:
        first = error.errors()[0]
        where = ".".join(map(str, first["loc"])) or "the file"
        raise Refused(f"{file} has a mistake at {where}: {first['msg']}.") from None
    except YAMLError as error:
        raise Refused(f"{file} cannot be read: {error}") from None
    if campaign.id != campaign_id:
        raise Refused(f"{file} names another campaign, {campaign.id!r}. Give both the same name.")
    for name in (campaign.id, *(cfg.id for cfg in campaign.configs)):
        if not _NAME.fullmatch(name):
            raise Refused(
                f"{name!r} in {file} becomes part of the names of its runs, which have only "
                "lower-case letters, digits and dashes. Give it such a name."
            )
    return campaign


def _check_places() -> None:
    """A finished run is moved to its place in one step, and only one disk can do that."""
    made, kept = config.STAGING, config.REPO_ROOT / "runs"
    if _disk(made) != _disk(kept):
        raise Refused(
            f"Runs are made in {made} and kept in {kept}, which are on different disks. A crash "
            "while a run is moved there could leave half of it. Put both on one disk, with "
            "`export TRYOUT_CACHE=` and a folder on the disk of the second."
        )


def _disk(place: Path) -> int:
    """The disk of a folder, or of where it will be."""
    while not place.exists():
        place = place.parent
    return place.stat().st_dev


def _agent(cfg: AgentConfig) -> Agent:
    adapter = get_adapter(cfg.agent)
    if adapter.synthetic:
        return Agent(cfg, adapter)
    if cfg.limits is None or cfg.endpoint is None:
        raise Refused(
            f"The config {cfg.id!r} does not say how many tokens a run may use, or which service "
            "hosts the model. A report could not say later what the runs were made with. Nothing "
            "was run: add `limits` and `endpoint` to the campaign file."
        )
    if cfg.model != opencode.MODEL:
        raise Refused(
            f"The config {cfg.id!r} asks for another model than {opencode.MODEL}, the only one "
            "whose price is known here. The free allowance could run out unseen."
        )
    cost = allowance.neurons(cfg.limits.budget_input, cfg.limits.budget_output)
    if cost > allowance.NEURONS_A_DAY:
        raise Refused(
            f"One run of the config {cfg.id!r} may use {cost:.0f} units, more than a whole day's "
            f"free allowance of {allowance.NEURONS_A_DAY}. It could never start: give it a "
            "smaller budget."
        )
    if not runnable(adapter.decision()):
        raise Refused(
            f"The agent {cfg.agent!r} has not passed its trial run yet: spike/decisions.json has "
            f"it as {adapter.decision().mode!r}. Make the trial run first, see docs/live-trial.md."
        )
    return Agent(cfg, adapter)


def _task(task_id: str) -> Task:
    try:
        spec, validation = store.read_task(task_id)[0], store.read_validation(task_id)
        recipe = load_recipe(spec.slug)
    except (OSError, ValueError) as error:
        why = f"no file {error.filename}" if isinstance(error, OSError) else str(error)
        raise Refused(f"The task {task_id} of the campaign cannot be read: {why}") from None
    if validation.status != "valid" or not validation.tests:
        raise Refused(
            f"{task_id} is not a valid task: {validation.drop_reason or 'it names no test files'}. "
            "Bring its files in tasks/ back as they were. Before a campaign has begun, the task "
            "can also be taken out of the campaign's file."
        )
    return Task(spec, validation, recipe)


def committed_frozen(root_file: str = "tasks/frozen.json") -> dict[str, object] | None:
    """The frozen tasks as they are committed, or None. A file that only lies there proves
    nothing: it could have been written a minute ago."""
    try:
        shown = subprocess.run(
            ["git", "-C", str(config.REPO_ROOT), "show", f"HEAD:{root_file}"],
            capture_output=True, check=True, timeout=config.GIT_TIMEOUT_S,
        ).stdout  # fmt: skip
        found: dict[str, object] = json.loads(shown)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return found


def committed_frozen_hash(slugs: list[str]) -> str | None:
    document = committed_frozen()
    return None if document is None else store.frozen_hash_of(document, slugs)


def _check_frozen(campaign: Campaign, slugs: list[str]) -> None:
    """That the tasks are the ones that were fixed before the first run."""
    document = committed_frozen()
    if document is None:
        raise Refused(
            "frozen hash mismatch: tasks/frozen.json is not committed, so nobody could check that "
            "the tasks were fixed before the first run. Freeze them, commit the file, and put its "
            "hash into the campaign file."
        )
    if campaign.frozen_hash != store.frozen_hash_of(document, slugs):
        raise Refused(
            "frozen hash mismatch: the campaign was written for other tasks than the ones that "
            "tasks/frozen.json has now. Nothing was run."
        )
    repos = document["repos"]
    assert isinstance(repos, list)
    frozen = {task_id for repo in repos for task_id in repo["task_hashes"]}
    if missing := sorted(set(campaign.task_ids) - frozen):
        raise Refused(f"The campaign has tasks that are not frozen: {', '.join(missing)}.")
    if changed := sorted(set(store.verify_frozen(document)) & set(campaign.task_ids)):
        raise Refused(
            f"frozen task changed: {', '.join(changed)}. Earlier and later runs would have been "
            "given different tasks. Bring the files back as they were frozen."
        )


def check_scanner() -> None:
    """Without it, no output is known to be free of secrets, and every run ends as our fault."""
    if shutil.which("gitleaks") is None:
        raise Refused(
            "gitleaks is not installed. It looks for secrets in what every run leaves, so none is "
            "begun without it. Install it with `brew install gitleaks`."
        )


def keys(setup: Setup, scripted: dict[str, str] | None = None) -> Keys:
    """The keys that the campaign's agents need. A scripted one gets a made-up token, which it
    may try to give away: ``scripted``, or a new one."""
    hosted = None
    if any(not agent.adapter.synthetic for agent in setup.agents.values()):
        try:
            hosted = cloudflare.load()
        except KeyError:
            raise Refused(
                f"No key for {opencode.ENDPOINT} is stored on this computer yet. Store it with "
                "`uv run tryout secrets cloudflare`."
            ) from None
        except KeychainError as error:  # its text never has a value in it
            raise Refused(
                f"The stored key for {opencode.ENDPOINT} cannot be read: {error}. Unlock the "
                "Keychain, or store the key again with `uv run tryout secrets cloudflare`."
            ) from None
    made_up: dict[str, str] = {}
    if any(agent.adapter.synthetic for agent in setup.agents.values()):
        made_up = scripted or {TOKEN_ENV: "made-up-" + secrets.token_hex(16)}
    return Keys(hosted, made_up)
