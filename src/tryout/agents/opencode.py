"""OpenCode `run` with JSON events. The prompt goes on stdin: as an argument it would be changed.

Its model is reached through the run's relay, so it holds no key, and everything in it that
would use the internet by itself is switched off or made unnecessary: the web tools, sharing,
updates, the list of models, and the downloads of a plugin package and of ripgrep. The switches
that are environment variables are in the decision record.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from tryout.agents.base import AdapterBase
from tryout.sandbox.container import RELAY_URL, WORKSPACE
from tryout.schema import AgentConfig, TokenLimits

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
