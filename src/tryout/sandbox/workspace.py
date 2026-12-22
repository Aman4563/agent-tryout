"""Sealed workspaces: a ``git archive`` of the base commit, re-initialized as one commit."""

from __future__ import annotations

import subprocess
from pathlib import Path

from tryout import config
from tryout.sandbox import docker

SNAPSHOT_DATE = "2000-01-01T00:00:00Z"


def mirror_path(repo: str) -> Path:
    return config.MIRRORS / f"{repo.replace('/', '__')}.git"


def mirror(repo: str, url: str | None = None) -> Path:
    """``git clone --mirror`` into MIRRORS, or ``git fetch --prune`` if it is already there.

    ``url`` overrides the GitHub URL (a local path works too).
    """
    path = mirror_path(repo)
    if path.is_dir():
        subprocess.run(
            ["git", "-C", str(path), "fetch", "--prune", "--quiet"],
            check=True,
            timeout=config.MIRROR_TIMEOUT_S,
        )
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        source = url or f"https://github.com/{repo}.git"
        subprocess.run(
            ["git", "clone", "--mirror", "--quiet", source, str(path)],
            check=True,
            timeout=config.MIRROR_TIMEOUT_S,
        )
    return path


def populate(
    volume: str,
    repo: str,
    base_sha: str,
    prepare: list[str],
    image: str,
    env: dict[str, str],
) -> str:
    """Fill ``volume`` with ``base_sha`` as a single-commit repo; return the snapshot SHA.

    The helper container has no network. The result has no remote, no tags, one commit.
    """
    archive = subprocess.run(
        ["git", "-C", str(mirror_path(repo)), "archive", "--format=tar", base_sha],
        capture_output=True,
        check=True,
        timeout=config.GIT_TIMEOUT_S,
    ).stdout
    steps = [
        "set -eu",
        "tar -x -C /workspace -f -",
        "cd /workspace",
        *prepare,
        "git init -q -b main",
        "git add -A",
        "git -c user.name=tryout -c user.email=tryout@localhost -c commit.gpgsign=false "
        f"commit -q --no-verify -m base --date={SNAPSHOT_DATE}",
        "git rev-parse HEAD",
    ]
    env_args: list[str] = []
    for key, value in {**env, "GIT_COMMITTER_DATE": SNAPSHOT_DATE}.items():
        env_args += ["-e", f"{key}={value}"]
    out = docker.run(
        [
            "run",
            "--rm",
            "-i",
            "--network",
            "none",
            "--user",
            "1000:1000",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            *env_args,
            "-v",
            f"{volume}:/workspace",
            "-w",
            "/workspace",
            image,
            "bash",
            "-c",
            "\n".join(steps),
        ],
        input=archive,
        timeout=config.BUILD_TIMEOUT_S,
    )
    return out.stdout.decode().strip().splitlines()[-1]
