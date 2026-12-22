"""The scripted fake agent: a test double whose runs are always ``synthetic``."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from pathlib import Path
from typing import Literal

from tryout.agents.base import AgentDecision, ExitClass, RawArtifacts
from tryout.schema import AgentConfig, Event, Usage

FAKE_DIR = Path(__file__).resolve().parents[3] / "tests" / "e2e" / "fake"
TOKEN_ENV = "TRYOUT_FAKE_TOKEN"  # noqa: S105 (an env var name)


class FakeAdapter:
    name = "fake"
    synthetic = True
    prompt_via: Literal["stdin", "file", "arg"] = "stdin"
    cli_mount = "/opt/cli"
    # The fake's credential file (``rotate-cred`` writes ``{"token": ...}``) and the field
    # names of the synthetic Claude-style blob tests inject.
    secret_fields = frozenset({"token", "accessToken", "refreshToken"})

    def decision(self) -> AgentDecision:
        script = FAKE_DIR / "fake_agent.py"
        sha = hashlib.sha256(script.read_bytes()).hexdigest() if script.is_file() else ""
        return AgentDecision.model_validate(
            {
                "cli": "fake",
                "version": "0",
                "artifact": {"url": "", "sha256": sha, "filename": "fake_agent.py"},
                "mode": "container",
                "launch": "headless",
                "egress": "connect",
                "auth": {
                    "kind": "env",
                    "env_name": TOKEN_ENV,
                    "file_rel": None,
                    "keychain": None,
                    "rotates": None,
                    "login_argv": [],
                    "login_port": None,
                },
                "allow_hosts": ["example.com"],
                "noise_hosts": [],
                "env": {},
                "deny_tools": [],
                "extra_args": [],
                "session_paths": [".fake/session", ".fake/account.json"],
                "terms": "clear",
                "terms_notes": "Scripted test double; never reported.",
                "reason": "",
            }
        )

    def cli_path(self) -> Path:
        return FAKE_DIR

    def argv(self, cfg: AgentConfig, prompt: str) -> list[str]:
        return ["python3", f"{self.cli_mount}/fake_agent.py", "--mode", cfg.model]

    def home_files(self, cfg: AgentConfig) -> dict[str, bytes]:
        return {}

    def export_cmds(self, native: Path) -> list[list[str]]:
        return []

    def normalize(self, raw: RawArtifacts) -> Iterator[Event]:
        raise NotImplementedError("fake: trajectory normalisation is not built yet")

    def usage(self, raw: RawArtifacts) -> Usage:
        raise NotImplementedError("fake: usage parsing is not built yet")

    def classify_exit(self, raw: RawArtifacts, exit_code: int | None) -> ExitClass:
        raise NotImplementedError("fake: exit classification is not built yet")
