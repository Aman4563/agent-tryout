"""Paths, constants and the tool fingerprint.

Modules read these attributes at call time (``config.STAGING``), so tests can redirect them.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path


def _cache_root() -> Path:
    override = os.environ.get("TRYOUT_CACHE")
    return Path(override).expanduser() if override else Path.home() / ".cache" / "agent-tryout"


def _git_toplevel(start: Path) -> Path | None:
    try:
        out = subprocess.run(
            ["git", "-C", str(start), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None
    return Path(out.stdout.strip())


CACHE: Path = _cache_root()
STAGING: Path = CACHE / "staging"
MIRRORS: Path = CACHE / "mirrors"
CLI_DIR: Path = CACHE / "cli"
QUEUE_DIR: Path = CACHE / "queue"
LOGS: Path = CACHE / "logs"

REPO_ROOT: Path = _git_toplevel(Path.cwd()) or Path.cwd()

# Names that may not appear in the repo description, topics, README H1 or first paragraph.
BRAND_WORDS: tuple[str, ...] = (
    "GPT",
    "ChatGPT",
    "Gemini",
    "Claude",
    "OpenAI",
    "Anthropic",
    "Grok",
    "xAI",
    "Llama",
    "Mistral",
    "Qwen",
    "DeepSeek",
    "OpenCode",
)

BOOTSTRAP_SEED = 4563

# Bounds on what is read back from a container (agent output is untrusted).
MAX_TAR_BYTES = 1536 * 1024 * 1024  # bytes streamed from a collector, archive overhead included
MAX_TREE_BYTES = 1024 * 1024 * 1024  # total size of the files in one collected tree
MAX_TREE_MEMBERS = 200_000  # entries in one collected tree
MAX_HOME_TAR_BYTES = 600 * 1024 * 1024  # HOME is a 512m tmpfs
# Agent output written to Mac files: over a cap, the agent is killed and the run void.
MAX_AGENT_STDOUT_BYTES = 512 * 1024 * 1024
MAX_AGENT_STDERR_BYTES = 64 * 1024 * 1024
MAX_PROXY_LOG_BYTES = 64 * 1024 * 1024
MAX_EXPORT_BYTES = 256 * 1024 * 1024  # each post-run export command's stdout
# A test run's JUnit file: 4 MB when 1,300 tests of click fail; at the cap, parsing takes 380 MB.
MAX_JUNIT_BYTES = 16 * 1024 * 1024
# The workspace while the agent works, with its .git and its caches: over a cap, the agent is
# stopped and the workspace is not kept. After an honest run with every test of the project, the
# largest of the seven tasks took 24 MB in 2,026 files, so both caps are some ninety times that.
# Neither is below what is taken of a workspace after the run (above).
MAX_WORKSPACE_BYTES = 2 * 1024 * 1024 * 1024
MAX_WORKSPACE_ENTRIES = 200_000
DISK_LOOK_S = 30.0  # between two looks at it
# With less free, the computer's disk is full: whatever fails is taken to fail for that.
FULL_DISK_BYTES = 5_000_000_000
MAX_CREDENTIAL_BYTES = 1024 * 1024  # a credential file read back after the run
# agent.diff: over it, the run is void and keeps no diff (an honest 127 MiB diff took 143 s of
# the 300 s budget to make, redact and scan, with git at 372 MiB, under its 512 MiB cap).
MAX_DIFF_BYTES = 128 * 1024 * 1024

# Subprocess timeouts, in seconds.
DOCKER_TIMEOUT_S = 300.0  # default for one docker CLI call
GIT_TIMEOUT_S = 300.0  # one host git call
COLLECT_TIMEOUT_S = 600.0  # streaming a tree out of a container
MIRROR_TIMEOUT_S = 1800.0  # cloning or fetching a mirror
BUILD_TIMEOUT_S = 1200.0  # one image build

# The tool's inputs: a change here is drift; bookkeeping files elsewhere are not.
TOOL_INPUTS: tuple[str, ...] = (
    "src",
    "docker",
    "recipes",
    "limits.yaml",
    "spike/decisions.json",
    "uv.lock",
)


def _git(root: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        check=True,
        timeout=GIT_TIMEOUT_S,
    ).stdout


def tool_sha(root: Path | None = None) -> str:
    """sha256 over ``path\\0bytes\\0`` of every git-tracked file under TOOL_INPUTS, by path."""
    base = root if root is not None else REPO_ROOT
    listed = _git(base, "ls-files", "-z", "--", *TOOL_INPUTS).split(b"\0")
    paths = sorted({p.decode() for p in listed if p})
    digest = hashlib.sha256()
    for rel in paths:
        file = base / rel
        data = file.read_bytes() if file.is_file() else b""
        digest.update(rel.encode() + b"\0" + data + b"\0")
    return digest.hexdigest()


def tool_inputs_clean(root: Path | None = None) -> bool:
    """True when ``git status --porcelain`` shows nothing under TOOL_INPUTS."""
    base = root if root is not None else REPO_ROOT
    return _git(base, "status", "--porcelain", "--", *TOOL_INPUTS).strip() == b""
