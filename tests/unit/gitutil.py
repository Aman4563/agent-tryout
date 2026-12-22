"""Run git in temp repos, isolated from the developer's global and system config."""

from __future__ import annotations

import os
import subprocess
import tempfile
from collections.abc import Sequence
from pathlib import Path


def git_env() -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "test",
            "GIT_AUTHOR_EMAIL": "test@localhost",
            "GIT_COMMITTER_NAME": "test",
            "GIT_COMMITTER_EMAIL": "test@localhost",
        }
    )
    return env


def git(root: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
        env=git_env(),
    )
    return out.stdout


def commit_all(root: Path, message: str) -> None:
    git(root, "add", "-A")
    git(root, "commit", "-q", "--no-gpg-sign", "-m", message)


def diff_trees(
    base_tar: Path | bytes,
    final_tar: Path | bytes,
    *,
    secrets: Sequence[bytes],
    ids: Sequence[bytes],
    untrusted: Sequence[bytes] = (),
    deadline: float | None = None,
) -> str:
    """``collect.write_diff``'s diff read back as text, for assertions on small trees (the
    spike never reads it whole)."""
    from tryout.sandbox import collect

    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp) / "agent.diff"
        collect.write_diff(base_tar, final_tar, dest, secrets=secrets, ids=ids,
                           untrusted=untrusted, deadline=deadline)  # fmt: skip
        return dest.read_bytes().decode("utf-8", "surrogateescape")
