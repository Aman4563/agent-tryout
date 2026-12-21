"""Grok CLI in headless stream-json mode; the prompt is a file in /tmp."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from tryout.agents.base import AdapterBase, session_id
from tryout.schema import AgentConfig

PROMPT_FILE = "/tmp/prompt.md"  # noqa: S108 (a tmpfs inside the agent container)
DEFAULT_MAX_TURNS = 150


class GrokAdapter(AdapterBase):
    name = "grok"
    binary = "grok"
    prompt_via: Literal["stdin", "file", "arg"] = "file"

    def argv(self, cfg: AgentConfig, prompt: str) -> list[str]:
        turns = cfg.max_turns if cfg.max_turns is not None else DEFAULT_MAX_TURNS
        argv = [
            self.cli_mount,
            "--prompt-file",
            PROMPT_FILE,
            "--output-format",
            "stream-json",
            "-m",
            cfg.model,
            "--always-approve",
            "--no-memory",
            "--disable-web-search",
            "--max-turns",
            str(turns),
            "--cwd",
            "/workspace",
        ]
        if cfg.effort is not None:
            argv += ["--effort", cfg.effort]
        return [*argv, *self.extras(cfg)]

    def export_cmds(self, native: Path) -> list[list[str]]:
        sid = session_id(native)
        # Traces stay local: `grok trace` never runs without --local.
        return [[self.cli_mount, "trace", sid, "--local"]] if sid else []
