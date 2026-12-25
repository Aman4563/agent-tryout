"""The agent decision record, the adapter protocol and the shared task prompt."""

from __future__ import annotations

import json
import posixpath
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import model_validator

from tryout import config
from tryout.schema import AgentConfig, Event, Strict, Usage

AgentName = Literal["claude_code", "grok", "opencode", "fake"]
DECISIONS = Path("spike/decisions.json")


class Artifact(Strict):
    url: str
    sha256: str
    filename: str


class Auth(Strict):
    kind: Literal["env", "file", "none"]
    env_name: str | None
    file_rel: str | None
    keychain: str | None
    rotates: bool | None
    login_argv: list[str]
    login_port: int | None


def _norm(rel: str) -> str:
    return posixpath.normpath(rel.strip() or ".")


def _covers(session_path: str, file_rel: str) -> bool:
    session, cred = _norm(session_path), _norm(file_rel)
    return session in (".", cred) or cred.startswith(session.rstrip("/") + "/")


class AgentDecision(Strict):
    """What the spike decided for one CLI (``spike/decisions.json``)."""

    cli: AgentName
    version: str
    artifact: Artifact
    mode: Literal["untested", "container", "excluded"]
    launch: Literal["headless", "none"]
    egress: Literal["connect", "sni"]
    auth: Auth
    allow_hosts: list[str]
    noise_hosts: list[str]
    env: dict[str, str]
    deny_tools: list[str]
    extra_args: list[str]
    session_paths: list[str]
    terms: Literal["unchecked", "clear", "doubt"]
    terms_notes: str
    reason: str

    @model_validator(mode="after")
    def _never_collect_the_credential(self) -> AgentDecision:
        cred = self.auth.file_rel
        if cred is not None:
            for session in self.session_paths:
                if _covers(session, cred):
                    raise ValueError(
                        f"session path {session!r} would collect the credential file {cred!r}"
                    )
        return self


def _resolve(path: Path | None) -> Path:
    chosen = path if path is not None else DECISIONS
    return chosen if chosen.is_absolute() else config.REPO_ROOT / chosen


def _read(path: Path | None) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(_resolve(path).read_text(encoding="utf-8"))
    return data


def load_decisions(path: Path | None = None) -> dict[str, AgentDecision]:
    """The ``agents`` key. Raises ValueError if a session path would collect a credential."""
    agents = _read(path)["agents"]
    return {name: AgentDecision.model_validate(raw) for name, raw in agents.items()}


def load_configs(path: Path | None = None) -> list[AgentConfig]:
    """The ``configs`` key, which Gate 1 fills."""
    return [AgentConfig.model_validate(raw) for raw in _read(path)["configs"]]


def runnable(d: AgentDecision) -> bool:
    return d.mode == "container" and d.terms == "clear" and bool(d.artifact.sha256)


@dataclass(frozen=True)
class RawArtifacts:
    native: Path
    stderr: Path
    session_tar: Path | None
    exports: dict[str, Path]
    relay: Path | None = None  # the log of the run's relay, which the agent cannot write to
    wall_s: float | None = None  # how long the run took, by the harness's own clock
    stopped: bool = False  # by the harness: the agent's last line may be cut off

    @classmethod
    def of(cls, run: Path) -> RawArtifacts:
        """What ``run_once`` keeps in a run's folder."""
        exports = {path.stem: path for path in sorted((run / "exports").glob("*.out"))}
        relay = run / "relay.jsonl"
        kept = relay if relay.is_file() else None
        meta = _meta(run / "meta.json")
        stopped = meta.get("timed_out") is True or meta.get("unwritten") is True
        stopped = stopped or meta.get("capped") is not None
        return cls(
            run / "native.ndjson", run / "stderr.log", None, exports, kept, _wall_s(meta), stopped
        )


def _meta(path: Path) -> dict[str, Any]:
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    return found if isinstance(found, dict) else {}


def _wall_s(meta: dict[str, Any]) -> float | None:
    wall = meta.get("wall_s")
    if isinstance(wall, bool) or not isinstance(wall, int | float):
        return None
    return float(wall) if 0 <= wall < 1e9 else None


@dataclass(frozen=True)
class ExitClass:
    kind: Literal[
        "ok",
        "rate_limited",
        "auth_failed",
        "out_of_budget",
        "provider_failed",  # the provider did not answer, and the agent got no further
        "relay_failed",  # our own fault
        "request_rejected",  # the provider took the last request for a wrong one; see ``reason``
        "error",
    ]
    reset_at: datetime | None
    reason: str = ""


class AgentAdapter(Protocol):
    name: str  # "claude_code" | "grok" | "opencode" | "fake"
    synthetic: bool  # True only for fake
    prompt_via: Literal["stdin", "file", "arg"]
    cli_mount: str  # where the pinned CLI is mounted read-only
    # Field names of the CLI's credential file whose values are secrets. The file is read
    # back after the run, when the agent could have written it: only these fields are taken.
    secret_fields: frozenset[str]

    def decision(self) -> AgentDecision: ...
    def cli_path(self) -> Path: ...
    def mounts(self) -> dict[str, Path]: ...  # more read-only files, by their place there
    def argv(self, cfg: AgentConfig, prompt: str) -> list[str]: ...
    def home_files(self, cfg: AgentConfig) -> dict[str, bytes]: ...
    def export_cmds(self, native: Path) -> list[list[str]]: ...
    def normalize(self, raw: RawArtifacts) -> Iterator[Event]: ...
    def usage(self, raw: RawArtifacts) -> Usage: ...
    def classify_exit(self, raw: RawArtifacts, exit_code: int | None) -> ExitClass: ...


class AdapterBase:
    """Shared plumbing for the real CLIs. Parsing arrives with the recorded golden files."""

    name: str
    synthetic = False
    binary: str

    def __init__(self, decision: AgentDecision | None = None) -> None:
        self._decision = decision

    @property
    def cli_mount(self) -> str:
        return f"/opt/cli/{self.binary}"

    @property
    def secret_fields(self) -> frozenset[str]:
        from tryout.secrets.redact import SECRET_FIELDS

        return SECRET_FIELDS.get(self.name, frozenset())

    def decision(self) -> AgentDecision:
        if self._decision is None:
            self._decision = load_decisions()[self.name]
        return self._decision

    def cli_path(self) -> Path:
        from tryout.agents import pins

        return pins.fetch(self.name)

    def mounts(self) -> dict[str, Path]:
        return {}

    def extras(self, cfg: AgentConfig) -> list[str]:
        return [*self.decision().extra_args, *cfg.extra_args]

    def home_files(self, cfg: AgentConfig) -> dict[str, bytes]:
        return {}

    def export_cmds(self, native: Path) -> list[list[str]]:
        return []

    def normalize(self, raw: RawArtifacts) -> Iterator[Event]:
        raise NotImplementedError(f"{self.name}: trajectory normalisation is not built yet")

    def usage(self, raw: RawArtifacts) -> Usage:
        raise NotImplementedError(f"{self.name}: usage parsing is not built yet")

    def classify_exit(self, raw: RawArtifacts, exit_code: int | None) -> ExitClass:
        raise NotImplementedError(f"{self.name}: exit classification is not built yet")


# A native event that can carry a session id is short; agent stdout (up to 512 MiB) is never read
# whole, and a longer line is skipped in reads of at most this many bytes.
_MAX_EVENT_BYTES = 1 << 20


def log_lines(native: Path, longest: int = _MAX_EVENT_BYTES) -> Iterator[bytes]:
    """The lines of ``native`` of at most ``longest`` bytes, read one at a time."""
    with open(native, "rb") as source:
        while line := source.readline(longest + 1):
            if len(line) <= longest:
                yield line
                continue
            while line and not line.endswith(b"\n"):
                line = source.readline(longest)


# A session id goes into an export command's argv as an argument: at most 128 characters of
# [A-Za-z0-9._:-], not starting with "-" (the CLI would read it as an option). Anything else
# (a NUL, which Popen refuses; an id over the system's argument limit; a space, a slash) is not
# a session id. Matched whole (fullmatch), on a length checked first.
_MAX_SESSION_ID = 128
_SESSION_ID = re.compile(r"[A-Za-z0-9._:][A-Za-z0-9._:-]*")


class SessionIdRejected(Exception):
    """The first session id in the agent's output is not of the strict form: no export runs.
    Carries no agent text."""


def session_id(native: Path, keys: tuple[str, ...] = ("session_id", "sessionId")) -> str | None:
    """The first session id found in a native NDJSON stream, if any (lines over
    ``_MAX_EVENT_BYTES`` are skipped, never read whole). The first non-empty string under one
    of ``keys`` decides: if it is not of the strict form, SessionIdRejected (a later valid one
    is not used)."""
    if not native.is_file():
        return None
    for line in log_lines(native):
        try:
            event = json.loads(line.decode("utf-8", "replace"))
        except (ValueError, RecursionError):
            # RecursionError: a line of deeply nested brackets, which is no event either.
            continue
        if isinstance(event, dict):
            for key in keys:
                value = event.get(key)
                if isinstance(value, str) and value:
                    if len(value) > _MAX_SESSION_ID or not _SESSION_ID.fullmatch(value):
                        raise SessionIdRejected("the session id is not of the strict form")
                    return value
    return None


def get_adapter(name: str) -> AgentAdapter:
    from tryout.agents.claude_code import ClaudeCodeAdapter
    from tryout.agents.fake import FakeAdapter
    from tryout.agents.grok import GrokAdapter
    from tryout.agents.opencode import OpenCodeAdapter

    adapters: dict[str, type[AgentAdapter]] = {
        "claude_code": ClaudeCodeAdapter,
        "grok": GrokAdapter,
        "opencode": OpenCodeAdapter,
        "fake": FakeAdapter,
    }
    if name not in adapters:
        raise KeyError(f"unknown agent: {name!r}")
    return adapters[name]()


def prompt_text(statement: str, interface_names: list[str], test_cmd_human: str) -> str:
    """The prompt every agent gets: statement, optional interface note, and the notes."""
    parts = [statement.rstrip(), ""]
    if interface_names:
        names = ", ".join(f"`{name}`" for name in interface_names)
        parts += [f"The tests will use: {names}.", ""]
    parts += [
        "Notes:",
        "- There is no internet access. Dependencies are already installed.",
        f"- Run tests with: {test_cmd_human}",
        "- Leave your changes in the working tree.",
    ]
    return "\n".join(parts) + "\n"
