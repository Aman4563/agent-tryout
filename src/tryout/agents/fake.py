"""The scripted fake agent: a test double whose runs are always ``synthetic``."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal

from tryout.agents.base import AgentDecision, ExitClass, RawArtifacts
from tryout.schema import AgentConfig, Event, ToolKind, Usage, clip

FAKE_DIR = Path(__file__).resolve().parents[3] / "tests" / "e2e" / "fake"
TOKEN_ENV = "TRYOUT_FAKE_TOKEN"  # noqa: S105 (an env var name)
_TOOLS: dict[str, ToolKind] = {"shell": "shell", "edit": "edit", "web": "web"}


def _clipped(value: Any) -> tuple[str | None, str | None]:
    return (None, None) if value is None else clip(str(value))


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

    def mounts(self) -> dict[str, Path]:
        return {}

    def argv(self, cfg: AgentConfig, prompt: str) -> list[str]:
        return ["python3", f"{self.cli_mount}/fake_agent.py", "--mode", cfg.model]

    def home_files(self, cfg: AgentConfig) -> dict[str, bytes]:
        return {}

    def export_cmds(self, native: Path) -> list[list[str]]:
        return []

    def normalize(self, raw: RawArtifacts) -> Iterator[Event]:
        """The script's own events. A result names the tool of the call it answers."""
        calls: dict[str, tuple[ToolKind, str]] = {}
        for line in raw.native.read_text(encoding="utf-8").splitlines():
            event = json.loads(line)
            kind = event["type"]
            if kind == "user":
                continue
            call = str(event.get("id", ""))
            if kind == "tool_call":
                tool = str(event["tool"])
                calls[call] = _TOOLS.get(tool, "other"), str(event.get("raw_tool", tool))
            kind_of_tool, raw_tool = calls.get(call, (None, None))
            input_, input_sha = _clipped(event.get("input"))
            output, output_sha = _clipped(event.get("output", event.get("text")))
            yield Event(
                t=event["t"], kind=kind, tool=kind_of_tool, raw_tool=raw_tool,
                input=input_, input_sha256=input_sha, output=output, output_sha256=output_sha,
                is_error=bool(event.get("is_error", False)), exit_code=event.get("exit_code"),
                tokens=None, call_id=call or None,
            )  # fmt: skip

    def usage(self, raw: RawArtifacts) -> Usage:
        raise NotImplementedError("fake: usage parsing is not built yet")

    def classify_exit(self, raw: RawArtifacts, exit_code: int | None) -> ExitClass:
        raise NotImplementedError("fake: exit classification is not built yet")
