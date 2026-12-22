"""Claude Code in headless stream-json mode; the prompt goes on stdin."""

from __future__ import annotations

from typing import Literal

from tryout.agents.base import AdapterBase
from tryout.schema import AgentConfig

DEFAULT_BUDGET_USD = 4.0


class ClaudeCodeAdapter(AdapterBase):
    name = "claude_code"
    binary = "claude"
    prompt_via: Literal["stdin", "file", "arg"] = "stdin"

    def argv(self, cfg: AgentConfig, prompt: str) -> list[str]:
        budget = cfg.max_budget_usd if cfg.max_budget_usd is not None else DEFAULT_BUDGET_USD
        argv = [
            self.cli_mount,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--model",
            cfg.model,
        ]
        if cfg.effort is not None:
            argv += ["--effort", cfg.effort]
        argv += [
            "--permission-mode",
            "bypassPermissions",
            "--strict-mcp-config",
            "--disallowedTools",
            "WebFetch",
            "WebSearch",
            "--max-budget-usd",
            f"{budget:g}",
        ]
        return [*argv, *self.extras(cfg)]
