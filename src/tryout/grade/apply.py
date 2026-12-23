"""Which part of an agent's change reaches the graded code.

A diff is text that names paths in several ways: a rename, a copy, a quoted name, a header that
says one thing and a body that says another. So nothing here reads paths out of it. git applies the
whole diff to the base, in an index and never on this disk, whose file system may ignore letter
case. The two trees are then compared file by file, each path gets a role, and the patch for the
grading container is made anew from the files that stay. What is judged is what is applied.

Files that steer the test runner are never applied, whatever they say. Whether they count as
tampering is for ``gates`` to say.
"""

from __future__ import annotations

import os
import subprocess
import tarfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO, Literal, NamedTuple

from tryout import config
from tryout.env.recipe import Recipe, matches_any

_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
_NO_BLOB = "0" * 40
_LINK = "120000"
MAX_READ_BYTES = 2 * 1024 * 1024  # of one file, for the gates; click's largest has 0.13 MiB
MAX_READ_FILES = 2000

# Read or run by pytest, Vitest, Jest or Python itself, by their name alone.
_RUNNER_FILES = [
    "**/conftest.py",
    "**/pytest.ini", "**/.pytest.ini", "**/pytest.toml", "**/.pytest.toml",
    "**/vitest.config.*", "**/vitest.workspace.*", "**/vitest.setup.*",
    "**/jest.config.*", "**/jest.setup.*", "**/setupTests.*",
    "**/sitecustomize.py", "**/usercustomize.py", "**/*.pth",
    # In the place of the test runner itself, where the workspace is on the import path.
    "**/pytest.py", "**/pytest/__init__.py", "**/_pytest/**", "**/pluggy/**", "**/pluggy.py",
    "**/iniconfig/**", "**/iniconfig.py",
]  # fmt: skip

Role = Literal["code", "test", "protected", "runner", "leftover"]


class HarnessVoid(RuntimeError):
    """The run says nothing about the agent, because the harness failed. ``reason`` is a fixed
    word, with a host at most. Never raised for something that the agent alone can bring about:
    that would let it take back a bad run."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class Entry(NamedTuple):
    mode: str
    blob: str
    size: int


@dataclass(frozen=True)
class Change:
    """One path that differs between the base and what the agent left. A file that moved is two."""

    path: str
    role: Role
    before: bytes | None  # None: not there
    after: bytes | None
    link: bool = False  # a link after the change; ``after`` is then its target
    unread: bool = False  # too large, or one of too many: the contents are left out


@dataclass(frozen=True)
class FilteredDiff:
    kept: str  # what is applied, with other bytes than UTF-8 as surrogates
    changes: list[Change] = field(default_factory=list)
    # Folders where a runner's settings can reach the hidden tests.
    near: frozenset[str] = frozenset({""})

    def paths(self, *roles: Role) -> list[str]:
        return [change.path for change in self.changes if change.role in roles]


def parents(path: str) -> list[str]:
    """Every folder above ``path``, from the nearest to the root, which is ``""``."""
    found = []
    while path:
        path = path.rpartition("/")[0]
        found.append(path)
    return found


def under(path: str, roots: Iterable[str]) -> bool:
    return any(path.startswith(root.rstrip("/") + "/") for root in roots)


class Trees:
    """git trees in a repository of their own inside ``folder``, without files on the disk."""

    def __init__(self, folder: Path) -> None:
        self._dir = folder / "trees.git"
        self._index = folder / "index"
        self.git("init", "-q", "--bare", str(self._dir), bare=False)

    def git(self, *args: str, stdin: bytes | None = None, bare: bool = True) -> bytes:
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env |= {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ATTR_SOURCE": _EMPTY_TREE,
            "GIT_INDEX_FILE": str(self._index),
        }
        where = [f"--git-dir={self._dir}"] if bare else []
        # Two names that differ in case are two files where the tests run.
        exact = ["-c", "core.ignorecase=false", "-c", "core.precomposeunicode=false"]
        return subprocess.run(
            ["git", *where, *exact, *args],
            input=stdin,
            capture_output=True,
            check=True,
            timeout=config.GIT_TIMEOUT_S,
            env=env,
        ).stdout

    def load(self, tar: Path | BinaryIO) -> str:
        """The tree of the files in ``tar``, which must come from a workspace that no agent has
        touched."""
        source = open(tar, "rb") if isinstance(tar, Path) else tar  # noqa: SIM115
        parts = [b"commit refs/heads/load\ncommitter t <t@localhost> 0 +0000\ndata 0\ndeleteall\n"]
        with source, tarfile.open(fileobj=source, mode="r:", errors="surrogateescape") as archive:
            for member in archive:
                name = member.name.removeprefix("./")
                if member.issym():
                    mode, data = _LINK, os.fsencode(member.linkname)
                elif member.isfile() or member.islnk():
                    content = archive.extractfile(member)
                    assert content is not None
                    mode, data = "100755" if member.mode & 0o100 else "100644", content.read()
                else:
                    continue
                quoted = os.fsencode(name).replace(b"\\", b"\\\\").replace(b'"', b'\\"')
                quoted = quoted.replace(b"\n", b"\\n")
                parts.append(b'M %s inline "%s"\n' % (mode.encode(), quoted))
                parts.append(b"data %d\n%s\n" % (len(data), data))
        self.git("fast-import", "--quiet", "--force", stdin=b"".join(parts))
        return self.git("rev-parse", "refs/heads/load^{tree}").decode().strip()

    def patched(self, tree: str, patch: bytes) -> str:
        """``tree`` with ``patch``. Raises CalledProcessError if it does not apply."""
        self.git("read-tree", tree)
        if patch:
            apply = ("apply", "--cached", "--binary", "--whitespace=nowarn", "-")
            self.git(*apply, stdin=patch)
        return self.git("write-tree").decode().strip()

    def entries(self, tree: str) -> dict[str, Entry]:
        found = {}
        for row in self.git("ls-tree", "-r", "-l", "-z", tree).split(b"\0")[:-1]:
            meta, _, name = row.partition(b"\t")
            mode, _, blob, size = meta.decode().split()
            entry = Entry(mode, blob, int(size) if size != "-" else 0)
            found[name.decode("utf-8", "surrogateescape")] = entry
        return found

    def replaced(self, tree: str, files: Mapping[str, Entry | None]) -> str:
        """``tree`` with each of ``files`` put in, or taken out where it is None."""
        self.git("read-tree", tree)
        rows = []
        for path, entry in sorted(files.items(), key=lambda item: item[1] is not None):
            mode, blob = (entry.mode, entry.blob) if entry else ("0", _NO_BLOB)
            rows.append(f"{mode} {blob}\t{path}\0".encode("utf-8", "surrogateescape"))
        self.git("update-index", "-z", "--index-info", stdin=b"".join(rows))
        return self.git("write-tree").decode().strip()

    def read(self, blobs: Iterable[str]) -> dict[str, bytes]:
        """The contents of ``blobs``, by their names."""
        out = self.git("cat-file", "--batch", stdin="".join(f"{b}\n" for b in blobs).encode())
        found, at = {}, 0
        while at < len(out):
            start = out.index(b"\n", at) + 1
            name, _, size = out[at:start].decode().split()
            found[name] = out[start : start + int(size)]
            at = start + int(size) + 1
        return found

    def diff(self, old: str, new: str) -> bytes:
        return self.git(
            "diff-tree", "-r", "-p", "--binary", "--full-index", "--no-renames", "--no-color",
            "--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/", old, new,
        )  # fmt: skip


def is_runner_file(path: str) -> bool:
    return matches_any(path, _RUNNER_FILES)


def _is_test(path: str, recipe: Recipe) -> bool:
    if path in recipe.split_overrides:
        return recipe.split_overrides[path] == "test"
    return matches_any(path, recipe.test_globs)


def _is_protected(path: str, recipe: Recipe) -> bool:
    return any(
        matches_any(path, [glob]) or path.startswith(glob.rstrip("/") + "/")
        for glob in recipe.protected_paths
    )


def _in_environment(path: str, environments: set[str]) -> bool:
    return "node_modules" in path.split("/")[:-1] or not environments.isdisjoint(parents(path))


def filter_diff(
    diff: bytes, recipe: Recipe, trees: Trees, base: str, hidden: Iterable[str]
) -> FilteredDiff:
    """Sort what ``diff`` changes in the tree ``base``. ``hidden`` are the paths of the hidden
    tests' patch: nothing of the agent's may stand on them, or in their way.

    Raises HarnessVoid if the diff does not apply: the harness made it from this very base.
    """
    try:
        final = trees.patched(base, diff)
    except subprocess.CalledProcessError:
        raise HarnessVoid("diff-apply") from None
    old, new = trees.entries(base), trees.entries(final)
    changed = sorted(
        path for path in {*old, *new}
        if (one := old.get(path)) is None or (two := new.get(path)) is None or one[:2] != two[:2]
    )  # fmt: skip
    reserved = set(hidden)
    # A virtual environment that the agent made for itself; the tests have their own.
    environments = {
        path.rpartition("/")[0]
        for path in changed
        if path.endswith("/pyvenv.cfg") and path not in old
    }

    def role(path: str) -> Role:
        if path in reserved or _is_test(path, recipe):
            return "test"
        if path not in old and _in_environment(path, environments):
            return "leftover"
        if _is_protected(path, recipe):
            return "protected"
        if is_runner_file(path) or matches_any(path, recipe.tamper_globs):
            return "runner"
        return "code"

    roles: dict[str, Role] = {path: role(path) for path in changed}
    # A file cannot stand where a folder of tests stays, nor below a file that stays.
    standing = {p for p in old if roles.get(p) != "code" or p in new} | reserved
    folders = {folder for path in standing for folder in parents(path)}
    for path in changed:
        blocked = path in folders or any(parent in standing for parent in parents(path))
        if roles[path] == "code" and path not in old and blocked:
            roles[path] = "test"

    kept = trees.replaced(base, {p: new.get(p) for p in changed if roles[p] == "code"})
    # The program first: no number of other files may keep it from being read.
    first = sorted(changed, key=lambda path: (not under(path, recipe.source_roots), path))
    unread = {
        path
        for number, path in enumerate(first)
        if roles[path] == "leftover"
        or number >= MAX_READ_FILES
        or any(side.size > MAX_READ_BYTES for side in (old.get(path), new.get(path)) if side)
    }
    wanted = {side.blob for path in changed if path not in unread
              for side in (old.get(path), new.get(path)) if side}  # fmt: skip
    contents = trees.read(wanted)
    changes = []
    for path in changed:
        one, two = old.get(path), new.get(path)
        changes.append(
            Change(
                path=path,
                role=roles[path],
                before=contents.get(one.blob) if one else None,
                after=contents.get(two.blob) if two else None,
                link=two is not None and two.mode == _LINK,
                unread=path in unread,
            )
        )
    near = {folder for path in reserved for folder in parents(path)} | {""}
    text = trees.diff(base, kept).decode("utf-8", "surrogateescape")
    return FilteredDiff(kept=text, changes=changes, near=frozenset(near))
