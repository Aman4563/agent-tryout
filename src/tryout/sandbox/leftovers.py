"""What a run that did not end left behind, removed when the next one starts.

A run that is killed, or whose computer loses power, cleans up nothing: its containers stay, one
with the key in its settings, and so does output that was never cleared of secrets. Every run
therefore holds a lock on a file of its own for as long as it lives, which the system gives up
for a run that dies, and so does everything that a grading starts. A file that nobody holds names
a run to look for by its label. Nothing without such a file is touched: other programs may label
their containers the same way.

A run that was stopped removes what it started but leaves its file, because docker may still be
creating what it was asked for: the next start looks once more, and then removes the file.
"""

from __future__ import annotations

import fcntl
import os
import re
import shutil
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from tryout import config
from tryout.sandbox import docker

# The name of a run: a campaign's has several parts, "click-1.small.s1.a1", with one dot between
# them. "." and ".." are none: they would stand for every run, or for the whole cache.
_PART = r"[a-z0-9][a-z0-9-]*"
_RUN = re.compile(rf"{_PART}(?:\.{_PART})*")


def _file(run_id: str) -> Path:
    return config.CACHE / "runs" / f"{run_id}.lock"


def _locked(path: Path, flags: int) -> int | None:
    """``path`` open and held by us alone, or None if another holds it or it is gone."""
    try:
        opened = os.open(path, os.O_RDWR | flags, 0o600)
    except FileNotFoundError:
        return None
    try:
        fcntl.flock(opened, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if os.path.samestat(os.fstat(opened), os.stat(path)):  # not removed in the meantime
            return opened
    except (BlockingIOError, FileNotFoundError):
        pass
    os.close(opened)
    return None


@contextmanager
def held(run_id: str) -> Iterator[None]:
    """Mark a run as going on for the block. ValueError for a name that ``sweep`` would not take
    for a run: what it left would never be found."""
    if not _RUN.fullmatch(run_id):
        raise ValueError(f"{run_id!r} cannot name a run")
    path = _file(run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    while (opened := _locked(path, os.O_CREAT)) is None:
        pass  # a sweep has it for a moment
    try:
        yield
    finally:
        os.close(opened)


def forget(run_id: str) -> None:
    """Nothing of the run is left to look for."""
    _file(run_id).unlink(missing_ok=True)


def sweep() -> None:
    """Remove what dead runs left, and say what that was. What can't be removed is named, and
    looked for again the next time."""
    for path in sorted(config.CACHE.glob("runs/*.lock")):
        if not _RUN.fullmatch(path.stem) or (opened := _locked(path, 0)) is None:
            continue
        try:
            _remove(path.stem)
        finally:
            os.close(opened)


def _remove(run_id: str) -> None:
    found = docker.by_label(run_id)
    left = docker.rm_by_label(run_id) if found else []
    # meta.json is written last, once everything beside it is cleared of secrets.
    staging = config.STAGING / run_id
    if staging.is_dir() and not (staging / "meta.json").exists():
        shutil.rmtree(staging, ignore_errors=True)
        found.append("its unfinished output")
        if staging.exists():
            left.append(f"the folder {staging}")
    if left:
        print(
            f"warning: {run_id} did not end, and what it left could not all be removed: "
            f"{', '.join(left)}. A container may hold the key in its settings.",
            file=sys.stderr,
        )
        return
    if found:
        print(
            f"removed what {run_id}, which did not end, left behind: {', '.join(found)}",
            file=sys.stderr,
        )
    forget(run_id)
