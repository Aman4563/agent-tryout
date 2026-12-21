"""Collect what the agent left: the workspace tree, its diff against the base, HOME files.

The diff is computed on the host from two tars. It never reads the agent's ``.git``, forced
adds defeat ``.gitignore`` tricks, and in-tree ``.gitattributes`` are ignored.
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

from tryout import config
from tryout.sandbox import docker

HOME = "/home/agent"
# The well-known empty tree: reading attributes from it ignores in-tree .gitattributes.
_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


def tar_workspace(volume: str, image: str, ignore_globs: list[str]) -> bytes:
    """Stream the workspace (minus ``.git`` and ``ignore_globs``) from a read-only collector."""
    excludes = ["--exclude=.git", *(f"--exclude={glob}" for glob in ignore_globs)]
    out = docker.run(
        [
            "run",
            "--rm",
            "--network",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--user",
            "1000:1000",
            "-v",
            f"{volume}:/workspace:ro",
            "-w",
            "/workspace",
            image,
            "tar",
            *excludes,
            "-cf",
            "-",
            ".",
        ]
    )
    return out.stdout


def _git(repo: Path, *args: str) -> bytes:
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ATTR_SOURCE": _EMPTY_TREE,
    }
    out = subprocess.run(
        [
            "git",
            "-c",
            "user.name=tryout",
            "-c",
            "user.email=tryout@localhost",
            "-c",
            "core.autocrlf=false",
            "-c",
            "core.hooksPath=/dev/null",
            *args,
        ],
        cwd=repo,
        env=env,
        capture_output=True,
        check=True,
    )
    return out.stdout


def _extract(data: bytes, dest: Path) -> None:
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        members = [m for m in tar.getmembers() if ".git" not in PurePosixPath(m.name).parts]
        tar.extractall(dest, members=members, filter="data")


def _empty_except_git(repo: Path) -> None:
    for child in repo.iterdir():
        if child.name == ".git":
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()


def diff_trees(base_tar: bytes, final_tar: bytes) -> str:
    """``git diff --cached --binary`` from the base tree to the final tree, built on the host."""
    config.STAGING.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=config.STAGING, prefix="diff-") as tmp:
        repo = Path(tmp)
        _git(repo, "init", "-q", "-b", "base")
        _extract(base_tar, repo)
        _git(repo, "add", "-A", "-f")
        _git(repo, "commit", "-q", "--allow-empty", "--no-verify", "--no-gpg-sign", "-m", "base")
        _empty_except_git(repo)
        _extract(final_tar, repo)
        _git(repo, "add", "-A", "-f")
        diff = _git(repo, "diff", "--cached", "--binary", "--no-color", "--no-ext-diff", "HEAD")
    return diff.decode("utf-8", "surrogateescape")


def _safe_home_path(rel: str) -> str:
    path = PurePosixPath(rel)
    if not rel or path.is_absolute() or ".." in path.parts:
        raise ValueError(f"HOME path must be relative and stay inside HOME: {rel!r}")
    return str(path)


def home_tar(container: str, paths: list[str]) -> bytes:
    """Tar HOME-relative paths out of a running container (``docker cp`` can't read tmpfs)."""
    safe = [_safe_home_path(p) for p in paths]
    if not safe:
        buf = io.BytesIO()
        tarfile.open(fileobj=buf, mode="w").close()
        return buf.getvalue()
    out = docker.run(
        ["exec", container, "tar", "-C", HOME, "-cf", "-", "--ignore-failed-read", "--", *safe],
        check=False,
    )
    if out.returncode != 0 or not out.stdout:
        raise RuntimeError(f"could not read HOME files from {container} (exit {out.returncode})")
    return out.stdout
