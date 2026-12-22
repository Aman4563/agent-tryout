"""The toy repo under tests/e2e/toyrepo: its image, and a mirror of it without hidden/."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from tryout import config
from tryout.sandbox import docker
from tryout.sandbox.workspace import mirror, mirror_path

SOURCE_ROOT = Path(__file__).resolve().parents[3]
TOY_ROOT = SOURCE_ROOT / "tests" / "e2e" / "toyrepo"
TOY_REPO = "local/toy"
# python:3.12-slim, pinned by its multi-arch index digest.
PYTHON_BASE = (
    "python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14"
)
# What the agent sees; hidden/ and the Dockerfile never enter the workspace.
WORKSPACE_FILES = ("pyproject.toml", "README.md", "toy", "tests")


def base_image(base: str = PYTHON_BASE) -> str:
    return docker.build(
        SOURCE_ROOT / "docker" / "base.Dockerfile", "tryout/base-toy", {"BASE": base}
    )


def toy_image() -> str:
    return docker.build(TOY_ROOT / "Dockerfile", "tryout/toy", {"BASE_IMAGE": base_image()})


def _git(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
        "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
    }
    out = subprocess.run(
        ["git", "-c", "user.name=toy", "-c", "user.email=toy@localhost", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=config.GIT_TIMEOUT_S,
    )
    return out.stdout.strip()


def toy_mirror(workdir: Path | None = None) -> str:
    """Commit the toy's visible files to a scratch repo, mirror it as TOY_REPO, return the SHA."""
    with tempfile.TemporaryDirectory() as tmp:
        src = workdir or Path(tmp) / "toy"
        src.mkdir(parents=True, exist_ok=True)
        for name in WORKSPACE_FILES:
            item = TOY_ROOT / name
            if item.is_dir():
                shutil.copytree(item, src / name, ignore=shutil.ignore_patterns("__pycache__"))
            else:
                shutil.copy2(item, src / name)
        _git(src, "init", "-q", "-b", "main")
        _git(src, "add", "-A")
        _git(src, "commit", "-q", "--no-gpg-sign", "-m", "toy base")
        sha = _git(src, "rev-parse", "HEAD")
        if mirror_path(TOY_REPO).exists():
            shutil.rmtree(mirror_path(TOY_REPO))
        mirror(TOY_REPO, url=str(src))
    return sha
