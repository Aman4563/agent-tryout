"""OpenCode `run` with JSON events; the prompt is the last argument."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from tryout.agents.base import AdapterBase, session_id
from tryout.schema import AgentConfig

CONFIG_FILE = ".config/opencode/opencode.json"


class OpenCodeAdapter(AdapterBase):
    name = "opencode"
    binary = "opencode"
    prompt_via: Literal["stdin", "file", "arg"] = "arg"

    def argv(self, cfg: AgentConfig, prompt: str) -> list[str]:
        return [
            self.cli_mount,
            "run",
            "--format",
            "json",
            "-m",
            cfg.model,
            "--auto",
            "--dir",
            "/workspace",
            *self.extras(cfg),
            prompt,
        ]

    def home_files(self, cfg: AgentConfig) -> dict[str, bytes]:
        denied = list(dict.fromkeys([*self.decision().deny_tools, "webfetch"]))
        settings = {"permission": dict.fromkeys(denied, "deny"), "autoupdate": False}
        return {CONFIG_FILE: (json.dumps(settings, indent=2) + "\n").encode()}

    def export_cmds(self, native: Path) -> list[list[str]]:
        sid = session_id(native, keys=("sessionID", "session_id", "sessionId"))
        return [[self.cli_mount, "export", sid]] if sid else []
