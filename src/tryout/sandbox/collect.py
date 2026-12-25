"""Collect what the agent left: the workspace tree, its diff against the base, HOME files.

Agent output is untrusted. So:
- trees are streamed to files with a byte cap and a timeout, never buffered whole;
- every tar member is checked before extraction: no git metadata under any spelling that
  a case-insensitive or Unicode-normalising filesystem (APFS) would treat as ``.git``, no
  absolute or escaping paths or links, no names that aren't UTF-8, and caps on member count and
  total size; then ``tarfile``'s ``data`` filter extracts;
- a name that this disk or git does not take is a refused tree too (``UnsafeTreeError``), which is
  the agent's own doing. It must not look like a fault of ours, which gives a run another try;
- the diff is computed on the host with the git directory *outside* the extracted tree
  (``--git-dir``/``--work-tree``), hooks and fsmonitor off, no global or system config and
  in-tree ``.gitattributes`` ignored. It never reads the agent's ``.git``, and forced adds
  defeat ``.gitignore`` tricks. The diff goes from git straight to a file, capped, and git is
  watched and stopped past a memory cap: it is never held in memory.
"""

from __future__ import annotations

import contextlib
import errno
import io
import os
import posixpath
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unicodedata
from collections import Counter
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, BinaryIO, Literal

from tryout import config
from tryout.sandbox import docker

if TYPE_CHECKING:
    from tryout.secrets.redact import Finding

HOME = "/home/agent"
# The well-known empty tree: reading attributes from it ignores in-tree .gitattributes.
_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
# Code points HFS+/APFS ignore when comparing names (the set git's is_hfs_dotgit skips).
_IGNORABLE = frozenset(
    "\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u206a\u206b\u206c\u206d\u206e\u206f\ufeff"
)
_CHUNK = 1 << 20
# A child's stderr goes to a temporary file, whose size is checked every _POLL_S while the child
# runs: past _MAX_ERR_BYTES the child is stopped. Only its last _ERR_TAIL bytes are read, for the
# error message.
_ERR_TAIL = 300
_MAX_ERR_BYTES = 16 << 20
_POLL_S = 0.01


class CollectError(RuntimeError):
    """Reading a tree out of a container failed, timed out or went over its cap. ``exit_code`` is
    set if the command ended by itself, ``complained`` if its stderr went over ours."""

    def __init__(
        self, message: str, exit_code: int | None = None, *, complained: bool = False
    ) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.complained = complained


class OutputCapped(CollectError):
    """A child's ``stream`` went over its cap of ``limit`` bytes. With ``keep_partial`` the first
    ``max_bytes`` of its stdout are kept, and otherwise nothing."""

    def __init__(self, message: str, stream: Literal["stdout", "stderr"], limit: int) -> None:
        super().__init__(message)
        self.stream = stream
        self.limit = limit


class DiffTooLargeError(CollectError):
    """The diff went over ``config.MAX_DIFF_BYTES`` (``code`` "diff_too_large"), or git over
    ``GIT_DIFF_MAX_BYTES`` of memory making it ("git_memory_capped"): the run is void and
    keeps no diff."""

    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code


class UnsafeTreeError(ValueError):
    """A collected tree holds something the host refuses to extract. The message may quote
    agent-chosen names; ``code`` is a fixed word, the only part a void reason may carry."""

    def __init__(self, message: str, code: str = "unsafe_tree") -> None:
        super().__init__(message)
        self.code = code


class SecretInTreeError(UnsafeTreeError):
    """A changed file holds a credential (in its bytes, name or link target). The run is
    void: a binary patch would carry the secret past redaction. Never names the value; the
    message names paths, ``kinds`` and ``id_kinds`` count the finding kinds (new secrets and
    new identifiers), the only part a void reason may carry."""

    def __init__(
        self, message: str, kinds: Counter[str], id_kinds: Counter[str] | None = None
    ) -> None:
        super().__init__(message, "secret_in_diff")
        self.kinds = kinds
        self.id_kinds = id_kinds or Counter()


class AccountIdInTreeError(UnsafeTreeError):
    """A changed file holds an account identifier the base did not (in its bytes, name or
    link target). The run is void and has no diff: redacting it would break the patch. The
    message gives kinds and counts only (``id_kinds``), never a path or the value."""

    def __init__(self, message: str, id_kinds: Counter[str]) -> None:
        super().__init__(message, ACCOUNT_ID_IN_DIFF)
        self.id_kinds = id_kinds


ACCOUNT_ID_IN_DIFF = "account_id_in_diff"


def write_all(sink: BinaryIO, data: bytes) -> None:
    """Without a buffer, a write on a disk that is almost full takes only a part."""
    rest = memoryview(data)
    while rest:
        rest = rest[sink.write(rest) :]


def stream_to_file(
    argv: list[str], dest: Path, *, max_bytes: int, timeout_s: float, keep_partial: bool = False
) -> Path:
    """Run ``argv`` and stream its stdout into ``dest``, at most ``max_bytes``, within
    ``timeout_s``. A child whose stderr passes ``_MAX_ERR_BYTES`` is stopped too, and so is one
    whose output cannot be written, as on a full disk. On any failure the partial file is removed
    and CollectError raised, OutputCapped if it was too much stdout. But with ``keep_partial`` a
    stream over either cap keeps what it wrote (at most ``max_bytes``) and raises OutputCapped, and
    a command that cannot start raises Popen's OSError or ValueError."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    over_cap = threading.Event()
    unwritten: list[OSError] = []
    with open(dest, "wb", buffering=0) as out, tempfile.TemporaryFile() as err:
        try:
            proc = subprocess.Popen(
                argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err
            )
        except (OSError, ValueError):
            # Nothing ran (an argument the system cannot pass, no such program): no file kept.
            dest.unlink(missing_ok=True)
            raise
        assert proc.stdout is not None
        source = proc.stdout

        def pump() -> None:
            written = 0
            try:
                while chunk := source.read(_CHUNK):
                    room = max_bytes - written
                    written += len(chunk)
                    if written > max_bytes:
                        if keep_partial:
                            write_all(out, chunk[:room])
                        over_cap.set()
                        proc.kill()
                        return
                    write_all(out, chunk)
            except OSError as error:
                unwritten.append(error)
                proc.kill()  # nobody would read on, and it would hang until its time is up

        reader = threading.Thread(target=pump, daemon=True)
        reader.start()
        timed_out = False
        stop_at = time.monotonic() + timeout_s
        while True:
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=max(min(_POLL_S, stop_at - time.monotonic()), 0))
            # Checked after an exit too: a child can write past the cap before the first check.
            err_over_cap = os.fstat(err.fileno()).st_size > _MAX_ERR_BYTES
            if proc.returncode is not None:
                break
            timed_out = time.monotonic() >= stop_at
            if err_over_cap or timed_out:
                proc.kill()
                proc.wait()
                break
        reader.join(timeout=10)
        source.close()
        size = os.fstat(err.fileno()).st_size
        detail = os.pread(err.fileno(), _ERR_TAIL, max(size - _ERR_TAIL, 0))
    reason = None
    if timed_out:
        reason = f"timed out after {timeout_s:g} s"
    elif unwritten:
        reason = f"could not be written: {unwritten[0].strerror}"
    elif over_cap.is_set():
        reason = f"exceeded {max_bytes} bytes"
    elif err_over_cap:
        reason = f"stopped: stderr exceeded {_MAX_ERR_BYTES} bytes"
    elif proc.returncode != 0:
        reason = f"exit {proc.returncode}: {detail.decode('utf-8', 'replace').strip()}"
    if keep_partial and not (timed_out or unwritten) and (over_cap.is_set() or err_over_cap):
        message = f"collecting {argv[0]} output {reason}; kept the first part"
        if over_cap.is_set():
            raise OutputCapped(message, "stdout", max_bytes)
        raise OutputCapped(message, "stderr", _MAX_ERR_BYTES)
    if reason is not None:
        dest.unlink(missing_ok=True)
        message = f"collecting {argv[0]} output {reason}"
        if over_cap.is_set() and not timed_out:
            raise OutputCapped(message, "stdout", max_bytes)
        by_itself = not (timed_out or err_over_cap or unwritten)
        code = proc.returncode if by_itself else None
        raise CollectError(message, code, complained=err_over_cap and not (timed_out or unwritten))
    return dest


# find names what is to be packed, and tar packs that and no more. If tar had to leave names out by
# itself, it would compare each of them with every part of every path, and some thousand folders in
# one another would take it longer than it has. Should find fail, tar is told of a file that is not
# there, so that it fails as well. The agent cannot make one: it is not in the workspace.
_PACK = r"""
export LC_ALL=C
{ find . "$@" -print0 || printf '%s\0' '/find gave up'; } |
    tar --null --no-recursion -cf - -T -
"""
# How tar ends that gives up on what it finds, or crashes on it (a segmentation fault). docker's own
# failures have other numbers, and a program that was killed has 128 and more for its signal.
_TAR_GAVE_UP = (1, 2, 139)


def tar_workspace(volume: str, image: str, ignore_globs: list[str], dest: Path) -> Path:
    """Stream the workspace (minus ``.git`` and ``ignore_globs``) from a read-only collector
    container into ``dest``, capped at ``config.MAX_TAR_BYTES``.

    A glob is held against a name, or against the end of a path if it has a slash.

    The collector is a root that may read every file, no more: an agent can close a file to its
    own user (``chmod 000``), and must not keep its work from being collected with that. Should
    tar give up on a workspace all the same, or not stop complaining of it, UnsafeTreeError: the
    reason lies in there."""
    name = f"collect-{secrets.token_hex(6)}"
    left_out: list[str] = []
    for glob in (".git", *ignore_globs):
        test = ["-path", f"*/{glob}"] if "/" in glob else ["-name", glob]
        left_out += [*test, "-prune", "-o"]
    argv = [
        "docker",
        "run",
        "--rm",
        "--name",
        name,
        "--label",
        "tryout.collect=1",
        "--log-driver",  # or Docker keeps a copy of all that it packs, on its own disk
        "none",
        *docker.READS_ALL,
        "-v",
        f"{volume}:/workspace:ro",
        "-w",
        "/workspace",
        image,
        "sh",
        "-c",
        _PACK,
        "tar",
        *left_out,
    ]
    try:
        return stream_to_file(
            argv, dest, max_bytes=config.MAX_TAR_BYTES, timeout_s=config.COLLECT_TIMEOUT_S
        )
    except CollectError as exc:
        # A cleanup that stalls must not replace the CollectError the caller handles.
        with contextlib.suppress(subprocess.TimeoutExpired):
            docker.run(["rm", "-f", name], check=False)
        if exc.exit_code in _TAR_GAVE_UP or exc.complained:
            raise UnsafeTreeError(f"tar gave up on the workspace: {exc}", "not_packed") from exc
        raise


def is_git_metadata_name(component: str) -> bool:
    """True if a filesystem might treat ``component`` as ``.git``: any case, Unicode
    normalisation (NFC/NFKC), ignorable code points, or trailing dots and spaces."""
    for form in ("NFC", "NFKC"):
        name = unicodedata.normalize(form, component)
        name = "".join(ch for ch in name if ch not in _IGNORABLE).rstrip(". ")
        folded = name.casefold()
        if folded == ".git" or folded == "git~1":
            return True
    return False


# PATH_MAX of Linux, where the agent works: nobody can open a file by a longer name.
_MAX_PATH = 4096
# Folders in one another. The disk of a Mac takes no more, as a path has 1,024 bytes there. Others
# do, but Python cannot remove a thousand of them, and that would look like a fault of ours.
_MAX_DEPTH = 500


def _is_utf8(name: str) -> bool:
    """Linux takes any bytes for a name. tarfile keeps those that are not UTF-8 as surrogates."""
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _collision_key(name: str) -> str:
    return unicodedata.normalize("NFC", posixpath.normpath(name)).casefold()


def _check_members(tar: tarfile.TarFile) -> list[tarfile.TarInfo]:
    members: list[tarfile.TarInfo] = []
    seen: dict[str, str] = {}
    total = 0
    for member in tar:
        members.append(member)
        if len(members) > config.MAX_TREE_MEMBERS:
            raise UnsafeTreeError(
                f"tree has more than {config.MAX_TREE_MEMBERS} members", "too_many_members"
            )
        total += max(member.size, 0)
        if total > config.MAX_TREE_BYTES:
            raise UnsafeTreeError(f"tree exceeds {config.MAX_TREE_BYTES} bytes", "tree_too_large")
        long = max(len(member.name), len(member.linkname)) > _MAX_PATH
        if long or member.name.count("/") > _MAX_DEPTH:
            raise UnsafeTreeError(f"a path is too long: {member.name[:100]!r}...", "path_too_long")
        if not _is_utf8(member.name):
            raise UnsafeTreeError(f"a name is not UTF-8: {member.name!r}", "name_not_utf8")
        path = PurePosixPath(member.name)
        if path.is_absolute() or ".." in path.parts:
            raise UnsafeTreeError(f"member path escapes the tree: {member.name!r}", "path_escapes")
        if any(is_git_metadata_name(part) for part in path.parts):
            raise UnsafeTreeError(f"tree holds git metadata: {member.name!r}", "git_metadata")
        # A case-insensitive host filesystem (APFS) would merge these and corrupt the diff.
        normal = posixpath.normpath(member.name)
        earlier = seen.setdefault(_collision_key(member.name), normal)
        if earlier != normal:
            raise UnsafeTreeError(
                f"paths collide on this host: {earlier!r} and {normal!r}", "path_collision"
            )
        if member.issym() or member.islnk():
            target = member.linkname
            base = posixpath.dirname(member.name) if member.issym() else ""
            resolved = posixpath.normpath(posixpath.join(base, target))
            if posixpath.isabs(target) or resolved == ".." or resolved.startswith("../"):
                raise UnsafeTreeError(
                    f"link points outside the tree: {member.name!r}", "link_escapes"
                )
            if any(is_git_metadata_name(part) for part in PurePosixPath(resolved).parts):
                raise UnsafeTreeError(
                    f"link points at git metadata: {member.name!r}", "link_to_git_metadata"
                )
        elif not (member.isfile() or member.isdir()):
            raise UnsafeTreeError(f"unsupported member type: {member.name!r}", "unsupported_member")
    return members


def _open_tar(source: Path | bytes) -> tarfile.TarFile:
    if isinstance(source, bytes):
        return tarfile.open(fileobj=io.BytesIO(source), mode="r:")
    return tarfile.open(source, mode="r:")


# tarfile's extraction filters had bypasses fixed in 3.12.11 (CVE-2025-4517 and others).
MIN_PYTHON = (3, 12, 11)

# What a disk says to a name that it can't hold. Which names those are is its own affair: a Mac
# takes fewer characters than the Linux that the agent works on, and shorter paths.
_NAME_REFUSED = (errno.EILSEQ, errno.ENAMETOOLONG)


def extract_tree(source: Path | bytes, dest: Path) -> None:
    """Check every member, then extract with tarfile's ``data`` filter. A disk that fails, as one
    that is full, raises its OSError."""
    if tuple(sys.version_info[:3]) < MIN_PYTHON:
        raise RuntimeError("extracting agent trees needs Python 3.12.11 or later")
    try:
        with _open_tar(source) as tar:
            members = _check_members(tar)
            tar.extractall(dest, members=members, filter="data")
    except tarfile.FilterError as exc:
        raise UnsafeTreeError(f"tar filter refused a member: {exc}", "filter_refused") from exc
    except tarfile.TarError as exc:
        raise UnsafeTreeError(f"unreadable tree archive: {exc}", "unreadable_archive") from exc
    except OSError as exc:
        if exc.errno not in _NAME_REFUSED:
            raise
        raise UnsafeTreeError(f"this disk does not take a name: {exc}", "refused_by_disk") from exc


def _over_budget() -> Exception:
    from tryout.secrets.redact import RedactionBudgetError

    return RedactionBudgetError("the tree diff went over the redaction budget")


def _check_deadline(deadline: float | None) -> None:
    """Past ``deadline`` (``time.monotonic()``), RedactionBudgetError."""
    if deadline is not None and time.monotonic() > deadline:
        raise _over_budget()


# git's diff holds every line of both versions of a file, about 43 bytes per newline (16 MiB of
# newlines: 692 MiB; 128 MiB: 1.6 GB), so it is watched like gitleaks and stopped past this.
GIT_DIFF_MAX_BYTES = 512 << 20


class HostGit:
    """git on the host over an untrusted work tree, with the git directory kept outside it.
    With a ``deadline``, each call starts only before it and gets only the time left."""

    def __init__(self, git_dir: Path, work_tree: Path, deadline: float | None = None) -> None:
        self.git_dir = git_dir
        self.work_tree = work_tree
        self.deadline = deadline

    def _timeout(self) -> float:
        """The time one call gets; past the deadline, RedactionBudgetError."""
        _check_deadline(self.deadline)
        timeout = config.GIT_TIMEOUT_S
        if self.deadline is not None:
            timeout = max(min(timeout, self.deadline - time.monotonic()), 0.001)
        return timeout

    def _argv(self, args: Sequence[str]) -> list[str]:
        return [
            "git",
            f"--git-dir={self.git_dir}",
            f"--work-tree={self.work_tree}",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.untrackedCache=false",
            "-c",
            "core.autocrlf=false",
            # Which names git takes is the same on every computer: the strictest rule.
            "-c",
            "core.protectHFS=true",
            "-c",
            "core.protectNTFS=true",
            "-c",
            "protocol.allow=never",
            "-c",
            "user.name=tryout",
            "-c",
            "user.email=tryout@localhost",
            *args,
        ]

    def _env(self) -> dict[str, str]:
        env = {
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ATTR_SOURCE": _EMPTY_TREE,
            "LC_ALL": "C",  # ``_add_final`` reads what git says
        }
        for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_CONFIG_PARAMETERS"):
            env.pop(key, None)
        return env

    def _late(self, timeout: float, argv: list[str]) -> Exception:
        if self.deadline is not None and timeout < config.GIT_TIMEOUT_S:
            return _over_budget()
        return subprocess.TimeoutExpired(argv, timeout)

    def run(self, *args: str) -> bytes:
        timeout = self._timeout()
        argv = self._argv(args)
        try:
            out = subprocess.run(
                argv,
                cwd=self.work_tree,
                env=self._env(),
                capture_output=True,
                check=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            raise self._late(timeout, argv) from None
        return out.stdout

    def write(self, out: BinaryIO, *args: str, max_bytes: int) -> None:
        """Run git with its stdout going straight to ``out``, never through memory, watched
        like gitleaks (``watch_child``): stopped once ``out`` is over ``max_bytes`` or git is
        over ``GIT_DIFF_MAX_BYTES`` of memory (DiffTooLargeError), or past its time (as
        ``run``). A git that fails, or whose memory cannot be read, raises CollectError or
        RuntimeError."""
        from tryout.secrets.redact import ChildStopped, watch_child

        timeout = self._timeout()
        argv = self._argv(args)
        try:
            code = watch_child(
                argv,
                out,
                max_output=max_bytes,
                max_memory=GIT_DIFF_MAX_BYTES,
                stop_at=time.monotonic() + timeout,
                cwd=self.work_tree,
                env=self._env(),
            )
        except ChildStopped as stop:
            if stop.why == "output":
                raise DiffTooLargeError(
                    f"the diff was over {max_bytes} bytes", "diff_too_large"
                ) from None
            if stop.why == "memory":
                raise DiffTooLargeError(
                    f"git went over {GIT_DIFF_MAX_BYTES} bytes of memory", "git_memory_capped"
                ) from None
            raise self._late(timeout, argv) from None
        if code != 0:
            raise CollectError(f"git {args[0]} failed with exit code {code}")


def _add_final(git: HostGit) -> None:
    """Add every file that the agent left. git takes no name that could stand for its own folder
    on some disk (``.git:x``), and no link where ``.gitmodules`` may be. It says so itself, so no
    list of its rules is kept here."""
    try:
        git.run("add", "-A", "-f")
    except subprocess.CalledProcessError as exc:
        if b"invalid path" not in exc.stderr:
            raise
        said = exc.stderr.decode("utf-8", "replace").strip()
        raise UnsafeTreeError(f"git does not take a name: {said}", "refused_by_git") from None


def _empty(folder: Path) -> None:
    for child in folder.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()


_KNOWN_SECRET_KINDS = frozenset({"secret", "name:secret", "link:secret"})


def _copy_changed(tree: Path, scan_dir: Path, changed: list[str]) -> None:
    for rel in changed:
        source, copy = tree / rel, scan_dir / rel
        copy.parent.mkdir(parents=True, exist_ok=True)
        if source.is_symlink():
            os.symlink(os.readlink(source), copy)
        elif source.is_file():
            shutil.copyfile(source, copy)


def _copy_base(git: HostGit, base_dir: Path, changed: set[str]) -> None:
    """The base commit's version of each changed path that existed there."""
    listing = git.run("ls-tree", "-r", "-z", "HEAD")
    for entry in filter(None, listing.split(b"\0")):
        meta, _, raw_path = entry.partition(b"\t")
        rel = os.fsdecode(raw_path)
        if rel not in changed:
            continue
        mode, kind, sha = meta.decode("ascii").split()
        if kind != "blob":
            continue
        data = git.run("cat-file", "blob", sha)
        copy = base_dir / rel
        copy.parent.mkdir(parents=True, exist_ok=True)
        if mode == "120000":
            os.symlink(os.fsdecode(data), copy)
        else:
            copy.write_bytes(data)


def _value_key(finding: Finding) -> tuple[str, str, str]:
    return finding.path, finding.kind, finding.fingerprint


_Key = tuple[str, str, str]


def _new_values(
    base: list[Finding],
    final: list[Finding],
    kinds: frozenset[str] | None,
    *,
    exclude: frozenset[str] = frozenset(),
) -> list[tuple[_Key, int]]:
    """(path, kind, fingerprint) keys found more often in ``final`` than in ``base``, with how
    many more: a multiset comparison without line numbers."""

    def wanted(f: Finding) -> bool:
        return (kinds is None or f.kind in kinds) and f.kind not in exclude

    before = Counter(_value_key(f) for f in base if wanted(f))
    after = Counter(_value_key(f) for f in final if wanted(f))
    return sorted((key, n - before[key]) for key, n in after.items() if n > before[key])


def _scan_changed(
    git: HostGit,
    tree: Path,
    work: Path,
    secrets: Sequence[bytes],
    ids: Sequence[bytes],
    deadline: float | None = None,
    untrusted: Sequence[bytes] = (),
) -> None:
    """Void the diff if an added or modified file holds a secret or a new account identifier.

    Known secret forms (the real values, their encodings and prefixes) always void. Token
    patterns and gitleaks hits void only where the agent added a value: a (path, kind,
    SHA-256 of the matched text) found more often in the final file than in the base file
    (0 for a new file). An existing fixture plus an unrelated edit, or the fixture moved to
    another line, stays a valid run; a replaced or duplicated value voids it. Account
    identifiers (``ids``) compare the same way, case-folded, so one the public base already
    held is not new: the diff can then carry it only as base content. Secrets read back after
    the run (``untrusted``) always void, as known forms do.
    """
    from tryout.secrets.redact import ID_KINDS, READBACK_KINDS, scan_tree

    secret_kinds = _KNOWN_SECRET_KINDS | READBACK_KINDS
    listed = git.run("diff", "--cached", "--name-only", "-z", "--no-renames", "--diff-filter=d")
    changed = [os.fsdecode(raw) for raw in filter(None, listed.split(b"\0"))]
    if not changed:
        return
    scan_dir, base_dir = work / "scan", work / "base"
    scan_dir.mkdir()
    base_dir.mkdir()
    _copy_changed(tree, scan_dir, changed)

    def scan(root: Path) -> list[Finding]:
        return scan_tree(
            root, list(secrets), ids=list(ids), untrusted=list(untrusted), deadline=deadline
        )

    final = scan(scan_dir)
    if not final:
        return
    _copy_base(git, base_dir, set(changed))
    base = scan(base_dir)
    always = [f for f in final if f.kind in secret_kinds]
    # Pattern hits compare by value (path, kind, hash of the matched text), as multisets and
    # without line numbers: a moved fixture is fine, a replaced or duplicated value is not.
    added = _new_values(base, final, None, exclude=secret_kinds | ID_KINDS)
    new_ids = _new_values(base, final, ID_KINDS)
    kinds: Counter[str] = Counter(f.kind for f in always)
    for (_, kind, _), n in added:
        kinds[kind] += n
    counts: Counter[str] = Counter()
    for (_, kind, _), n in new_ids:
        counts[kind] += n
    reasons: list[str] = []
    if always or added:
        shown = [f"{f.path}:{f.line}:{f.kind}" for f in always]
        shown += [f"{path}:{kind} (+{n} new value)" for (path, kind, _), n in added]
        more = f" (+{len(shown) - 10} more)" if len(shown) > 10 else ""
        reasons.append(f"changed files hold a secret: {', '.join(shown[:10])}{more}")
    if new_ids:
        tally = ", ".join(f"{kind} x{n}" for kind, n in sorted(counts.items()))
        reasons.append(f"{ACCOUNT_ID_IN_DIFF}: changed files hold an account identifier ({tally})")
    if always or added:
        raise SecretInTreeError("; ".join(reasons), kinds, counts)
    if reasons:
        raise AccountIdInTreeError("; ".join(reasons), counts)


def write_diff(
    base_tar: Path | bytes,
    final_tar: Path | bytes,
    dest: Path,
    *,
    secrets: Sequence[bytes],
    ids: Sequence[bytes],
    untrusted: Sequence[bytes] = (),
    deadline: float | None = None,
) -> None:
    """Write ``git diff --cached --binary`` from the base tree to the final tree, built on the
    host, to ``dest``, as git's own bytes.

    Before the diff is produced, every added or modified file is scanned on raw bytes for
    ``secrets`` (every form the redactor knows), account identifiers (``ids``, the same forms,
    any case) and token patterns: ``git diff --binary`` base85-encodes binaries, so redacting
    the diff text afterwards cannot work. Patterns and identifiers count only where the agent
    added them (see ``_scan_changed``); secrets read back after the run (``untrusted``) count
    anywhere. Both required keywords must be given, so no caller can forget.

    The diff goes from git straight to a file in the private work folder, never through
    memory, and moves to ``dest`` only once whole: over ``config.MAX_DIFF_BYTES``, or with git
    over ``GIT_DIFF_MAX_BYTES`` of memory, git is stopped and DiffTooLargeError raised, and no
    diff is written. The work folder, with both trees, lies beside ``dest``, in the run's own
    folder: what removes that of a run that was killed removes it too.

    Raises UnsafeTreeError if either tree fails the member checks, SecretInTreeError if a
    changed file holds a secret (its message also names new identifiers, if any), and
    AccountIdInTreeError if it holds a new account identifier but no secret. Every step (each
    extraction, git call and the scan) starts only before ``deadline`` (``time.monotonic()``),
    and a git call gets only the time left: past it, RedactionBudgetError. The work folder is
    removed on every path.
    """
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix="diff-") as tmp:
        git_dir, tree = Path(tmp) / "git", Path(tmp) / "tree"
        tree.mkdir()
        git = HostGit(git_dir, tree, deadline=deadline)
        git.run("init", "-q", "-b", "base")
        _check_deadline(deadline)
        extract_tree(base_tar, tree)
        git.run("add", "-A", "-f")
        git.run("commit", "-q", "--allow-empty", "--no-verify", "--no-gpg-sign", "-m", "base")
        _check_deadline(deadline)
        _empty(tree)
        extract_tree(final_tar, tree)
        # Re-hash every file: a same-size edit with the same mtime (and, on Linux, a
        # reused inode) would look unchanged to the index's stat check.
        git.run("read-tree", "--empty")
        _add_final(git)
        _scan_changed(git, tree, Path(tmp), secrets, ids, deadline, untrusted)
        patch = Path(tmp) / "agent.diff"
        with open(patch, "xb") as out:
            git.write(
                out,
                "diff", "--cached", "--binary", "--no-color", "--no-ext-diff", "HEAD",
                max_bytes=config.MAX_DIFF_BYTES,
            )  # fmt: skip
        os.replace(patch, dest)


def _safe_home_path(rel: str) -> str:
    path = PurePosixPath(rel)
    if not rel or path.is_absolute() or ".." in path.parts:
        raise ValueError(f"HOME path must be relative and stay inside HOME: {rel!r}")
    return str(path)


def home_tar(container: str, paths: list[str], dest: Path) -> Path:
    """Tar HOME-relative paths out of a running container (``docker cp`` can't read tmpfs)
    into ``dest``, which is returned: extract it from there (``extract_tree(dest, ...)``), never
    read it whole.

    Capped at ``config.MAX_HOME_TAR_BYTES`` (HOME itself is a 512m tmpfs)."""
    safe = [_safe_home_path(p) for p in paths]
    if not safe:
        tarfile.open(dest, mode="w").close()
        return dest
    argv = ["docker", *docker.EXEC_AS_AGENT, container]
    argv += ["tar", "-C", HOME, "-cf", "-", "--ignore-failed-read"]
    stream_to_file(
        [*argv, "--", *safe],
        dest,
        max_bytes=config.MAX_HOME_TAR_BYTES,
        timeout_s=config.COLLECT_TIMEOUT_S,
    )
    if dest.stat().st_size == 0:
        dest.unlink()
        raise CollectError(f"no HOME archive from {container}")
    return dest
