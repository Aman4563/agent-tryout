"""What a campaign was begun with. It is written down before the first run and held to for all
others: runs made with two tools, images or settings could not be told apart in the report."""

from __future__ import annotations

import hashlib
from datetime import date
from pathlib import Path

from tryout import config, store
from tryout.campaign.setup import Refused, Setup
from tryout.env.validate import image_for
from tryout.sandbox import docker
from tryout.schema import Manifest

# The parts that may not change, and what a person calls them.
_PARTS = {
    "tool_sha": "this tool",
    "cli": "the agent's program",
    "images": "the images of the tasks",
    "configs": "the settings of the agents",
    "frozen_hash": "the frozen tasks",
    "engine": "the processors or the memory of Docker",
    "campaign_file": "the campaign file",
}


def path(campaign_id: str) -> Path:
    return config.REPO_ROOT / "campaigns" / campaign_id / "manifest.json"


def read(campaign_id: str) -> Manifest | None:
    file = path(campaign_id)
    return Manifest.model_validate_json(file.read_bytes()) if file.is_file() else None


def engine() -> dict[str, int]:
    """What Docker may use of this computer. A run's time depends on it."""
    said = docker.run(["info", "--format", "{{.NCPU}} {{.MemTotal}}"]).stdout.split()
    return {"processors": int(said[0]), "memory_bytes": int(said[1])}


def images(setup: Setup) -> dict[str, str]:
    """The digest of each task's image, which has to be the one that the task was checked in."""
    found = {}
    for task_id, task in setup.tasks.items():
        found[task_id] = image_for(task.recipe, task.spec.base_sha)
        if found[task_id] != task.validation.image_digest:
            raise Refused(
                f"The image of {task_id} is not the one that the task was checked in, so its tests "
                "could end in another way. Check it again with `uv run tryout validate "
                f"{task_id}`, or bring the old image back."
            )
    return found


def _now(setup: Setup, digests: dict[str, str]) -> Manifest:
    campaign = setup.campaign
    made_of = campaign.model_dump_json(exclude={"p90_job_minutes"})
    pins: dict[str, dict[str, str]] = {}
    for agent in setup.agents.values():
        d = agent.adapter.decision()
        pins[agent.cfg.agent] = {"version": d.version, "sha256": d.artifact.sha256}
    return Manifest(
        schema_version=1,
        campaign=campaign.id,
        tool_sha=config.tool_sha(),
        cli=pins,
        images=digests,
        configs=campaign.configs,
        frozen_hash=campaign.frozen_hash,
        bootstrap_seed=config.BOOTSTRAP_SEED,
        engine=engine(),
        campaign_file=hashlib.sha256(made_of.encode()).hexdigest(),
        amendments=[],
    )


def keep(setup: Setup, digests: dict[str, str], day: date, amend: str | None = None) -> Manifest:
    """Write the manifest before the first run. Later, refuse whatever is no longer as it says, or
    write the change down with the reason ``amend``. Returns the one that holds from now on."""
    if not config.tool_inputs_clean():
        raise Refused(
            "There are changes to this tool that are not committed, so nobody could say later "
            f"what the runs were made with. Commit them first: {', '.join(config.TOOL_INPUTS)}."
        )
    now, old = _now(setup, digests), read(setup.campaign.id)
    if old is None:
        store.write_json_atomic(path(setup.campaign.id), now)
        return now
    changed = [name for part, name in _PARTS.items() if getattr(now, part) != getattr(old, part)]
    if not changed:
        return old
    if amend is None:
        raise Refused(
            f"The campaign began with something else than there is now: {', '.join(changed)}. Runs "
            "made with both could not be told apart. Go back to what it was, or accept the change "
            f"for all further runs with `uv run tryout run {setup.campaign.id} --amend-manifest "
            '--reason "why"`. The report shows the reason.'
        )
    amendment = {
        "day": day.isoformat(),
        "reason": amend,
        "changed": ", ".join(changed),
        "old_tool_sha": old.tool_sha,
        "new_tool_sha": now.tool_sha,
    }
    now.amendments = [*old.amendments, amendment]
    store.write_json_atomic(path(setup.campaign.id), now)
    return now
