"""A pull request's diff, split per file into a code patch and a test patch.

Diffs come from other people's repositories. The text is only ever cut between files, never
rewritten, so the two patches hold the diff's own bytes; a path that is not plainly inside the
repository, a link or a submodule makes the whole diff unusable.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import unicodedata
from collections.abc import Iterator
from pathlib import Path

from tryout import config
from tryout.env.recipe import Recipe, matches_any
from tryout.sandbox.workspace import mirror_path
from tryout.schema import Strict

MAX_DIFF_BYTES = 16 * 1024 * 1024  # far over any pull request the size filter keeps
_SHA_RE = re.compile(r"[0-9a-f]{40}")
_FILE = "diff --git "
_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
_QUOTED = re.compile(r'"((?:[^"\\]|\\.)*+)"')
_ESCAPE = re.compile(r'\\(?:([abtnvfr"\\])|([0-3][0-7]{2})|(.?))')
_ESCAPES = dict(zip('abtnvfr"\\', '\a\b\t\n\v\f\r"\\', strict=True))
# The mode of a file before or after the change: only plain files are taken.
_MODE = re.compile(r"(?:(?:new file|deleted file|old|new) mode |index \S+ )(\d+)")
_NAME_LOOKS_LIKE_TEST = re.compile(r"test|spec", re.IGNORECASE)


class DiffError(ValueError):
    """This diff cannot become a task; ``reason`` goes into the mining log."""

    reason = "unreadable_diff"


class UnsafeDiffError(DiffError):
    reason = "unsafe_path"


class DiffTooLargeError(DiffError):
    reason = "diff_too_large"


class FilePatch(Strict):
    path: str  # after the change; for a deleted file, the path it had
    old_path: str | None  # before the change; None for a new file
    text: str  # this file's part of the diff, unchanged
    is_binary: bool


class SplitResult(Strict):
    code_patch: str
    test_patch: str
    ambiguous: list[str]  # paths in neither patch, for a person to settle


def _unquote(body: str) -> str:
    """The name inside git's C-style quotes."""

    def plain(match: re.Match[str]) -> str:
        letter, octal, _ = match.groups()
        if letter:
            return _ESCAPES[letter]
        if octal:
            return chr(int(octal, 8) + 0xDC00) if int(octal, 8) > 127 else chr(int(octal, 8))
        raise DiffError(f"unknown escape in a quoted path: {match[0]!r}")

    # Octal bytes over 127 pass as surrogates, so that they decode together as UTF-8.
    try:
        return _ESCAPE.sub(plain, body).encode("utf-8", "surrogateescape").decode("utf-8")
    except UnicodeError:
        raise DiffError("a path is not UTF-8") from None


def _name(token: str) -> str:
    """A path as git writes it alone on a line, quoted or not."""
    if not token.startswith('"'):
        return token
    match = _QUOTED.fullmatch(token)
    if not match:
        raise DiffError("a quoted path does not end")
    return _unquote(match[1])


def _header_names(rest: str) -> tuple[str, str] | None:
    """Both names on the ``diff --git`` line, or None when only a rename can tell them apart."""
    if rest.startswith('"'):
        match = _QUOTED.match(rest)
        if not match or rest[match.end() : match.end() + 1] != " ":
            raise DiffError("a quoted path does not end")
        return _unquote(match[1]), _name(rest[match.end() + 1 :])
    if rest.endswith('"'):  # an unquoted name holds no quote mark
        first, _, second = rest.partition(' "')
        return first, _name('"' + second)
    middle = len(rest) // 2
    if rest[middle : middle + 1] == " " and rest[2:middle] == rest[middle + 3 :]:
        return rest[:middle], rest[middle + 1 :]
    return None


def _header(text: str) -> Iterator[str]:
    """The lines of one file's part that come before its content."""
    start = 0
    while start < len(text):
        end = text.find("\n", start)
        end = len(text) if end < 0 else end
        line = text[start:end]
        if line.startswith("@@ "):
            return
        yield line
        if line == "GIT binary patch":
            return
        start = end + 1


def _parse_file(text: str) -> FilePatch:
    lines = _header(text)
    rest = next(lines)[len(_FILE) :]
    moved: dict[str, str] = {}
    sides: dict[str, str] = {}
    is_binary = is_new = False
    for line in lines:
        if line.startswith(("rename from ", "copy from ")):
            moved["old"] = _name(line.split(" ", 2)[2])
        elif line.startswith(("rename to ", "copy to ")):
            moved["new"] = _name(line.split(" ", 2)[2])
        elif line.startswith(("--- ", "+++ ")):
            # git ends a name that holds a space with a tab
            sides[line[0]] = _name(line[4:].removesuffix("\t"))
        elif line.startswith("new file mode "):
            is_new = True
        elif line == "GIT binary patch" or line.startswith("Binary files "):
            is_binary = True
    names = _header_names(rest)
    if moved:
        if len(moved) != 2:
            raise DiffError("a rename names one side only")
        expected = f"a/{moved['old']}", f"b/{moved['new']}"
        if names is None and rest == " ".join(expected):
            names = expected
        if names != expected:
            raise DiffError("a rename does not match its header")
    if names is None or not names[0].startswith("a/") or not names[1].startswith("b/"):
        raise DiffError("a file header does not name one path")
    old, new = names[0][2:], names[1][2:]
    if not old or not new or (not moved and old != new):
        raise DiffError("a file header does not name one path")
    if sides.get("-", names[0]) not in (names[0], "/dev/null"):
        raise DiffError("the old path does not match the header")
    if sides.get("+", names[1]) not in (names[1], "/dev/null"):
        raise DiffError("the new path does not match the header")
    return FilePatch(path=new, old_path=None if is_new else old, text=text, is_binary=is_binary)


def parse_diff_files(diff: str) -> list[FilePatch]:
    """The files of a ``git diff``; their texts joined are ``diff`` again.

    Inside a file's part every line starts with a mark or is base-85 text, so no content can
    look like the start of the next file. Raises ``DiffError`` on anything git does not write.
    The paths are as the diff names them: ``check_safe`` says whether they can be used.
    """
    if not diff:
        return []
    if not diff.startswith(_FILE):
        raise DiffError("not a git diff")
    parts = diff.split("\n" + _FILE)
    texts = [parts[0], *(_FILE + part for part in parts[1:])]
    return [_parse_file(text + "\n") for text in texts[:-1]] + [_parse_file(texts[-1])]


def _is_safe(path: str) -> bool:
    if path.startswith("-") or "\\" in path:
        return False
    # Control, format, surrogate and line-separator characters: nothing a reader can see.
    if any(unicodedata.category(char) in ("Cc", "Cf", "Cs", "Zl", "Zp") for char in path):
        return False
    return all(
        part not in ("", ".", "..") and part.casefold() not in (".git", "git~1")
        for part in path.split("/")
    )


def check_safe(file: FilePatch) -> None:
    """Raise ``UnsafeDiffError`` unless ``file`` is a plain file inside the repository."""
    for path in (file.path, file.old_path):
        if path is not None and not _is_safe(path):
            raise UnsafeDiffError(f"unsafe path {path!r}")
    for line in _header(file.text):
        mode = _MODE.fullmatch(line)
        if mode and not mode[1].startswith("100"):
            raise UnsafeDiffError(f"{file.path!r} is a link or a submodule")


def _under(path: str, root: str) -> bool:
    return path.startswith(root.rstrip("/") + "/")


def _side(path: str, recipe: Recipe) -> str | None:
    """ "code", "test", or None when the path does not settle it."""
    if path in recipe.split_overrides:
        return recipe.split_overrides[path]
    if matches_any(path, recipe.test_globs):
        return None if any(_under(path, root) for root in recipe.source_roots) else "test"
    return None if _NAME_LOOKS_LIKE_TEST.search(path.rpartition("/")[2]) else "code"


def split_diff(diff: str, recipe: Recipe) -> SplitResult:
    """Give each file of ``diff`` to the code patch or the test patch.

    A path that could be either is listed as ambiguous and is in neither patch, unless the
    recipe settles it. So is a file moved between code and tests.
    """
    patches: dict[str, list[str]] = {"code": [], "test": []}
    ambiguous = []
    for file in parse_diff_files(diff):
        check_safe(file)
        side = _side(file.path, recipe)
        if file.path not in recipe.split_overrides and file.old_path is not None:
            side = side if side == _side(file.old_path, recipe) else None
        if side is None:
            ambiguous.append(file.path)
        else:
            patches[side].append(file.text)
    return SplitResult(
        code_patch="".join(patches["code"]),
        test_patch="".join(patches["test"]),
        ambiguous=ambiguous,
    )


def _changed(file: FilePatch, sign: str) -> list[str]:
    if file.is_binary:
        return []
    _, _, content = file.text.partition("\n@@ ")
    # The first line is what is left of the first hunk's header.
    return [line[1:] for line in content.split("\n")[1:] if line.startswith(sign)]


def added_lines(diff: str) -> list[str]:
    """The lines ``diff`` adds, without their mark."""
    return [line for file in parse_diff_files(diff) for line in _changed(file, "+")]


def line_counts(diff: str) -> dict[str, tuple[int, int]]:
    """For each path, how many lines ``diff`` adds and removes; none for a binary file."""
    return {
        file.path: (len(_changed(file, "+")), len(_changed(file, "-")))
        for file in parse_diff_files(diff)
    }


def _git(
    repo: str, *args: str, stdin: bytes | None = None, extra: dict[str, str] | None = None
) -> bytes:
    """git in the mirror of ``repo``, blind to the machine's and the repository's settings."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env |= {
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ATTR_SOURCE": _EMPTY_TREE,
        **(extra or {}),
    }
    return subprocess.run(
        ["git", "-C", str(mirror_path(repo)), *args],
        input=stdin,
        capture_output=True,
        check=True,
        timeout=config.GIT_TIMEOUT_S,
        env=env,
    ).stdout


def _check_sha(sha: str) -> None:
    if not _SHA_RE.fullmatch(sha):
        raise ValueError(f"not a full commit id: {sha!r}")


def gold_diff(repo: str, merge_sha: str) -> tuple[str, str]:
    """The commit before the merge, and what the merge changed, from the mirror of ``repo``."""
    _check_sha(merge_sha)
    try:
        base = _git(repo, "rev-parse", "--verify", f"{merge_sha}^1").decode().strip()
    except subprocess.CalledProcessError:
        raise DiffError(f"{merge_sha} has no parent in the mirror") from None
    # The diff of a renamed link does not say that it is one, so the modes are read apart.
    changes = _git(repo, "diff", "--raw", "-z", "--no-renames", "--no-abbrev", base, merge_sha)
    for change in changes.split(b"\0")[:-1:2]:
        if not all(mode.startswith((b"100", b"000")) for mode in change[1:].split()[:2]):
            raise UnsafeDiffError(f"{merge_sha} changes a link or a submodule")
    diff = _git(
        repo, "diff", "--binary", "--full-index", "--find-renames", "--no-color",
        "--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/", base, merge_sha,
    )  # fmt: skip
    if len(diff) > MAX_DIFF_BYTES:
        raise DiffTooLargeError(f"the diff has {len(diff)} bytes")
    try:
        return base, diff.decode("utf-8")
    except UnicodeDecodeError:
        raise DiffError("the diff is not UTF-8 text") from None


def rebuilds_merge(repo: str, base: str, merge_sha: str, split: SplitResult) -> bool:
    """True when each patch applies to ``base`` alone, and both together give the merge."""
    _check_sha(base)
    _check_sha(merge_sha)
    with tempfile.TemporaryDirectory() as tmp:
        objects = Path(tmp) / "objects"
        objects.mkdir()
        scratch = {
            "GIT_INDEX_FILE": str(Path(tmp) / "index"),
            "GIT_OBJECT_DIRECTORY": str(objects),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": f'"{mirror_path(repo) / "objects"}"',
        }
        apply = ("apply", "--cached", "--binary", "--whitespace=nowarn")
        code, test = split.code_patch.encode(), split.test_patch.encode()
        try:
            _git(repo, "read-tree", base, extra=scratch)
            _git(repo, *apply, "--check", stdin=code, extra=scratch)
            _git(repo, *apply, stdin=test, extra=scratch)
            _git(repo, *apply, stdin=code, extra=scratch)
        except subprocess.CalledProcessError:
            return False
        built = _git(repo, "write-tree", extra=scratch)
    return built == _git(repo, "rev-parse", f"{merge_sha}^{{tree}}")


def patched_texts(repo: str, base: str, patch: str, paths: list[str]) -> dict[str, str]:
    """The text of ``paths`` once ``patch`` is applied to ``base``, from the mirror of ``repo``."""
    _check_sha(base)
    with tempfile.TemporaryDirectory() as tmp:
        objects = Path(tmp) / "objects"
        objects.mkdir()
        scratch = {
            "GIT_INDEX_FILE": str(Path(tmp) / "index"),
            "GIT_OBJECT_DIRECTORY": str(objects),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": f'"{mirror_path(repo) / "objects"}"',
        }
        _git(repo, "read-tree", base, extra=scratch)
        apply = ("apply", "--cached", "--binary", "--whitespace=nowarn")
        _git(repo, *apply, stdin=patch.encode(), extra=scratch)
        return {path: _git(repo, "show", f":{path}", extra=scratch).decode() for path in paths}


def files_at(repo: str, commit: str) -> list[str]:
    """Every path of ``commit``, sorted."""
    _check_sha(commit)
    listing = _git(repo, "ls-tree", "-r", "-z", "--name-only", commit)
    return sorted(listing.decode("utf-8", "surrogateescape").split("\0")[:-1])


def file_at(repo: str, commit: str, path: str) -> str:
    _check_sha(commit)
    return _git(repo, "show", f"{commit}:{path}").decode()


def has_colliding_paths(repo: str, commit: str) -> bool:
    """True when two paths of ``commit`` are one file on a disk that ignores case."""
    _check_sha(commit)
    seen: set[str] = set()
    folders: dict[str, str] = {}
    listing = _git(repo, "ls-tree", "-r", "-z", "--name-only", commit)
    for path in listing.decode("utf-8", "surrogateescape").split("\0")[:-1]:
        key = unicodedata.normalize("NFC", path).casefold()
        if key in seen:
            return True
        seen.add(key)
        folder = path.rpartition("/")[0]
        while folder:
            known = folders.setdefault(unicodedata.normalize("NFC", folder).casefold(), folder)
            if known != folder:
                return True
            folder = folder.rpartition("/")[0]
    return not seen.isdisjoint(folders)
