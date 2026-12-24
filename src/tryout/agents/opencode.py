"""OpenCode `run` with JSON events. The prompt goes on stdin: as an argument it would be changed.

Its model is reached through the run's relay, so it holds no key, and everything in it that
would use the internet by itself is switched off or made unnecessary: the web tools, sharing,
updates, the list of models, and the downloads of a plugin package and of ripgrep. The switches
that are environment variables are in the decision record.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

from tryout.agents.base import AdapterBase, ExitClass, RawArtifacts
from tryout.agents.normalize import read_log
from tryout.sandbox.allowance import next_reset
from tryout.sandbox.container import RELAY_URL, WORKSPACE
from tryout.sandbox.relay import RelayEntry, RelayLog, read_relay_log
from tryout.schema import AgentConfig, Event, TokenLimits, Usage

MODEL = "@cf/zai-org/glm-4.7-flash"
ENDPOINT = "Cloudflare Workers AI"
# The two sizes of a run. The day's free allowance has room for two small ones or a large one.
# The model takes 131,072 tokens. The agent is told less, so that it shortens its history early.
LIMITS = {
    "small": TokenLimits(budget_input=750_000, budget_output=24_000, context=32_768, output=8_192),
    "large": TokenLimits(
        budget_input=1_500_000, budget_output=40_000, context=32_768, output=8_192
    ),
}
PROVIDER = "relay"
WEB_TOOLS = ("webfetch", "websearch")
_HOME = ".config/opencode"
CONFIG_FILE = f"{_HOME}/opencode.json"
_PLUGIN = "@opencode-ai/plugin"
_EXPORT_ALL = (
    '"$0" db "SELECT id FROM session ORDER BY time_created" </dev/null | while read -r id; do '
    'case $id in ses_*) "$0" export "$id" </dev/null ;; esac; done'
)


def _relay_log(raw: RawArtifacts) -> RelayLog:
    text = raw.relay.read_text(encoding="utf-8", errors="replace") if raw.relay else ""
    return read_relay_log(text)


def _again(entry: RelayEntry) -> datetime | None:
    """When the provider takes requests again, if it said so."""
    over = datetime.fromisoformat(entry.ts) + timedelta(milliseconds=entry.ms)
    if entry.outcome == "allowance":
        return next_reset(over)
    return None if entry.retry_after_s is None else over + timedelta(seconds=entry.retry_after_s)


def _why(entry: RelayEntry) -> str:
    """Why the provider took a request for a wrong one, in fixed words."""
    if entry.upstream_status == 413:
        return "too-long"
    return entry.reason or "wrong-request"


def _agree(one: tuple[int, int], other: tuple[int, int]) -> bool:
    return all(abs(a - b) <= max(a, b) / 100 for a, b in zip(one, other, strict=True))


class OpenCodeAdapter(AdapterBase):
    name = "opencode"
    binary = "opencode"
    prompt_via: Literal["stdin", "file", "arg"] = "stdin"

    def argv(self, cfg: AgentConfig, prompt: str) -> list[str]:
        return [
            self.cli_mount,
            "run",
            "--format",
            "json",
            "-m",
            f"{PROVIDER}/{cfg.model}",
            "--auto",
            "--dir",
            WORKSPACE,
            *self.extras(cfg),
        ]

    def mounts(self) -> dict[str, Path]:
        """Its search tools run ripgrep. Without one on the PATH it would download it."""
        from tryout.agents import pins

        return {"/usr/local/bin/rg": pins.fetch("ripgrep")}

    def home_files(self, cfg: AgentConfig) -> dict[str, bytes]:
        if cfg.limits is None:
            raise ValueError(f"{cfg.id}: OpenCode has to be told the limits of its model")
        # What the public list of models says of this one, but for its limits and its price.
        model = {
            "name": cfg.model,
            "reasoning": True,
            "interleaved": {"field": "reasoning_content"},
            "tool_call": True,
            "temperature": True,
            "attachment": False,
            "modalities": {"input": ["text"], "output": ["text"]},
            "limit": {"context": cfg.limits.context, "output": cfg.limits.output},
        }
        provider = {
            "npm": "@ai-sdk/openai-compatible",
            "name": cfg.endpoint or PROVIDER,
            # The relay sets its own time limits, and a request may have to wait for its turn.
            "options": {"baseURL": RELAY_URL, "headerTimeout": False},
            "models": {cfg.model: model},
        }
        denied = dict.fromkeys([*self.decision().deny_tools, *WEB_TOOLS], "deny")
        settings = {
            "$schema": "https://opencode.ai/config.json",  # it would write this in by itself
            "enabled_providers": [PROVIDER],
            "provider": {PROVIDER: provider},
            "permission": denied,
            "share": "disabled",
            "autoupdate": False,
            "snapshot": False,
            "agent": {"title": {"disable": True}},  # or a request goes to naming the session
            # The task's own settings are not read, only its notes for agents.
            "instructions": [f"{WORKSPACE}/AGENTS.md"],
        }
        # It installs a package for plugins into this folder, unless it looks installed.
        lock = {"packages": {"": {"dependencies": {_PLUGIN: self.decision().version}}}}
        return {
            CONFIG_FILE: (json.dumps(settings, indent=2) + "\n").encode(),
            f"{_HOME}/package.json": b"{}\n",
            f"{_HOME}/package-lock.json": (json.dumps(lock) + "\n").encode(),
            f"{_HOME}/node_modules/.keep": b"",
        }

    def export_cmds(self, native: Path) -> list[list[str]]:
        """Every session, one after the other: the output has only the main one, not those of
        subagents. Their names come from OpenCode's database, not from its output."""
        return [["sh", "-c", _EXPORT_ALL, self.cli_mount]]

    def normalize(self, raw: RawArtifacts) -> Iterator[Event]:
        yield from read_log(raw).events

    def usage(self, raw: RawArtifacts) -> Usage:
        """The tokens are the provider's own counts, as the relay has them. OpenCode adds up what
        it was told, which only serves to check them: the agent can write it. A relay log that is
        not whole, or a request that the provider did not count, leaves the sum unknown."""
        log, relay = read_log(raw), _relay_log(raw)
        counted = relay.used if relay.whole and not relay.estimated else None
        cached = [entry.cached_tokens for entry in relay.entries if entry.counts == "provider"]
        told = [count for count in cached if count is not None]
        return Usage(
            input_tokens=counted[0] if counted else None,
            output_tokens=counted[1] if counted else None,
            cache_read_tokens=sum(told) if counted and len(told) == len(cached) else None,
            cache_write_tokens=None,  # the provider has no such count
            cost_usd=0.0,
            cost_source="free",
            model_ids=log.models,
            duration_ms=None if raw.wall_s is None else round(raw.wall_s * 1000),
            sources_agree=_agree(counted, log.used) if counted and log.used else None,
        )

    def classify_exit(self, raw: RawArtifacts, exit_code: int | None) -> ExitClass:
        """What ended the run. Whose fault it was is taken from the relay's records alone: the
        agent can write into its own log, and what it says can sound like a refusal."""
        relay = _relay_log(raw)
        # Our own fault comes first: it may be behind any other that the log shows.
        # A relay that reached the end of its own time left the agent without its model.
        broken = any(entry.reason == "internal-error" for entry in relay.entries)
        if not relay.whole or relay.by_itself or broken:
            return ExitClass("relay_failed", None)
        if relay.ended is not None:
            if relay.ended_by == "budget":
                return ExitClass("out_of_budget", None)
            if relay.ended_by == "key":
                return ExitClass("auth_failed", None)
            return ExitClass("rate_limited", _again(relay.ended))
        # The last request that went to the provider and was not cut off by the relay's own stop.
        asked = [entry for entry in relay.entries if entry.tries and entry.outcome != "stopped"]
        # A reply that the relay stopped because it held the key is no more the agent's doing.
        if asked and asked[-1].outcome in ("failed", "withheld"):
            return ExitClass("provider_failed", None)
        if asked and asked[-1].outcome == "rejected":
            return ExitClass("request_rejected", None, _why(asked[-1]))
        failed = exit_code != 0 or read_log(raw).failed
        return ExitClass("error" if failed else "ok", None)
