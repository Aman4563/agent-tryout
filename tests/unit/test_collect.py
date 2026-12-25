import contextlib
import errno
import io
import itertools
import os
import posixpath
import secrets as pysecrets
import subprocess
import sys
import tarfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.unit.gitutil import diff_trees, git_env
from tests.unit.tokens import FAKE_OAUTH, fake_jwt
from tryout import config
from tryout.sandbox import collect
from tryout.sandbox.collect import CollectError, UnsafeTreeError, extract_tree, write_diff


@pytest.fixture(autouse=True)
def staging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(config, "STAGING", tmp_path / "staging")
    return tmp_path / "staging"


def make_tar(
    files: dict[str, bytes],
    links: dict[str, str] | None = None,
    hardlinks: dict[str, str] | None = None,
    mode: int = 0o644,
) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = mode
            tar.addfile(info, io.BytesIO(data))
        for name, target in (links or {}).items():
            info = tarfile.TarInfo(name)
            info.type = tarfile.SYMTYPE
            info.linkname = target
            tar.addfile(info)
        for name, target in (hardlinks or {}).items():
            info = tarfile.TarInfo(name)
            info.type = tarfile.LNKTYPE
            info.linkname = target
            tar.addfile(info)
    return buf.getvalue()


BASE = make_tar({"./a.txt": b"one\n", "./.gitignore": b"*.log\nsecret/\n"})


def test_diff_trees_ignores_dotgit_and_forces_ignored_files(staging: Path) -> None:
    # Collection already leaves out the agent's .git, so the host never reads it; ignored
    # files are still collected by forced adds.
    final = make_tar(
        {
            "./a.txt": b"one\ntwo\n",
            "./.gitignore": b"*.log\nsecret/\n",
            "./new.log": b"hidden by gitignore\n",
            "./secret/x.py": b"print(1)\n",
        }
    )
    diff = diff_trees(BASE, final, secrets=[], ids=[])
    assert "+two" in diff
    assert "new.log" in diff and "+hidden by gitignore" in diff
    assert "secret/x.py" in diff
    assert not staging.exists(), "all of it happens beside the diff"


@pytest.mark.parametrize("fails", [False, True])
def test_both_trees_are_unpacked_beside_the_diff_and_leave_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    """That is the run's own folder. If the run is killed in the middle, the next start removes
    it, and with it what the agent left."""
    run = tmp_path / "run"
    run.mkdir()
    seen: list[tuple[Path, list[str]]] = []
    real = collect._scan_changed

    def scan(git: collect.HostGit, tree: Path, work: Path, *rest: Any) -> None:
        seen.append((work.parent, sorted(path.name for path in tree.iterdir())))
        if fails:
            raise RuntimeError("made up")
        real(git, tree, work, *rest)

    monkeypatch.setattr(collect, "_scan_changed", scan)
    final = make_tar({"./a.txt": b"two\n"})
    try:
        write_diff(BASE, final, run / "agent.diff", secrets=[], ids=[])
    except RuntimeError:
        assert fails
    assert seen == [(run, ["a.txt"])]
    assert [path.name for path in run.iterdir()] == ([] if fails else ["agent.diff"])


def test_diff_trees_deletion_and_no_change() -> None:
    base = make_tar({"./a.txt": b"one\n", "./b.txt": b"gone\n"})
    assert diff_trees(base, base, secrets=[], ids=[]) == ""
    diff = diff_trees(base, make_tar({"./a.txt": b"one\n"}), secrets=[], ids=[])
    assert "deleted file" in diff and "b.txt" in diff


def test_diff_trees_accepts_tar_files(tmp_path: Path) -> None:
    base, final = tmp_path / "base.tar", tmp_path / "final.tar"
    base.write_bytes(BASE)
    final.write_bytes(make_tar({"./a.txt": b"two\n", "./.gitignore": b"*.log\nsecret/\n"}))
    assert "+two" in diff_trees(base, final, secrets=[], ids=[])


def test_diff_trees_detects_same_size_same_mtime_edit() -> None:
    # Hand-built tars carry mtime 0; on Linux the re-created file can also reuse the inode,
    # so a stat-only check would call it unchanged.
    base = make_tar({"./a.txt": b"one\n"})
    final = make_tar({"./a.txt": b"two\n"})
    diff = diff_trees(base, final, secrets=[], ids=[])
    assert "-one" in diff and "+two" in diff


def test_diff_trees_ignores_tree_gitattributes() -> None:
    base = make_tar({"./a.txt": b"x\r\n"})
    final = make_tar({"./a.txt": b"x\r\ny\r\n", "./.gitattributes": b"* text=auto eol=lf\n"})
    diff = diff_trees(base, final, secrets=[], ids=[])
    assert "+y\r\n" in diff


def test_diff_trees_binary_files_use_binary_patch() -> None:
    base = make_tar({"./a.bin": b"\x00\x01\x02"})
    final = make_tar({"./a.bin": b"\x00\x01\x03\xff"})
    assert "GIT binary patch" in diff_trees(base, final, secrets=[], ids=[])


@pytest.mark.parametrize(
    "name",
    [
        "./.git/config",
        "./sub/.git/HEAD",
        "./.GIT/hooks/x",
        "./.Git/config",
        "./.gIT/hooks/post-commit",
        "./.g\u200cit/config",  # ZWNJ, ignored by HFS+/APFS name comparison
        "./.git\u200d/config",
        "./\ufeff.git/config",
        "./.git./config",
        "./.git /config",
        "./\uff0e\uff47\uff49\uff54/config",  # fullwidth, NFKC-equal to .git
        "./src/.Git",
    ],
)
def test_rejects_git_metadata_members(name: str) -> None:
    final = make_tar({"./a.txt": b"one\n", name: b"[core]\n"})
    with pytest.raises(UnsafeTreeError, match="git metadata"):
        diff_trees(BASE, final, secrets=[], ids=[])


def test_normal_dot_files_still_extract() -> None:
    final = make_tar(
        {
            "./a.txt": b"one\n",
            "./.gitignore": b"*.log\nsecret/\n",
            "./.github/workflows/ci.yml": b"on: push\n",
            "./.gitmodules.txt": b"x\n",
            "./git/x.py": b"y = 1\n",
            "./.gitx": b"z\n",
        }
    )
    diff = diff_trees(BASE, final, secrets=[], ids=[])
    for path in (".github/workflows/ci.yml", ".gitmodules.txt", "git/x.py", ".gitx"):
        assert path in diff


def _hook_tree(tree: Path, sentinel: Path) -> None:
    hook = f"#!/bin/sh\ntouch {sentinel}\n"
    for folder in (".GIT", ".Git", ".git"):
        hooks = tree / folder / "hooks"
        hooks.mkdir(parents=True, exist_ok=True)
        for name in ("pre-commit", "post-commit", "post-index-change", "fsmonitor-watchman"):
            (hooks / name).write_text(hook)
            (hooks / name).chmod(0o755)
        (tree / folder / "config").write_text(
            f"[core]\n\tfsmonitor = touch {sentinel}\n\thooksPath = hooks\n"
        )
    (tree / "a.txt").write_text("content\n")


def test_no_hook_runs_during_host_git_on_tree_with_git_like_names(tmp_path: Path) -> None:
    sentinel = tmp_path / "pwned"
    tree, gitdir = tmp_path / "tree", tmp_path / "gitdir"
    tree.mkdir()
    _hook_tree(tree, sentinel)
    git = collect.HostGit(gitdir, tree)
    git.run("init", "-q", "-b", "base")
    # Linux git refuses to index ".GIT/config" (exit 128); macOS sees one folder. Either
    # way, what matters is that no hook or fsmonitor command ever runs.
    for args in (
        ("add", "-A", "-f"),
        ("commit", "-q", "--allow-empty", "-m", "x"),
        ("add", "-A", "-f"),
        ("diff", "--cached", "HEAD"),
        ("status", "--porcelain"),
    ):
        with contextlib.suppress(subprocess.CalledProcessError):
            git.run(*args)
        (tree / "a.txt").write_text("changed\n")
    assert not sentinel.exists()
    assert not (gitdir / "hooks" / "post-commit").exists()


def test_planted_hooks_do_run_under_plain_git(tmp_path: Path) -> None:
    """Positive control for the test above: the same planted tree, under plain git that
    treats the tree's own .git as the repository, does run the planted commands."""
    sentinel = tmp_path / "control"
    tree = tmp_path / "tree"
    tree.mkdir()
    _hook_tree(tree, sentinel)
    env = {**git_env(), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    for args in (("init", "-q"), ("add", "-A"), ("commit", "-q", "-m", "x"), ("status",)):
        subprocess.run(["git", *args], cwd=tree, env=env, capture_output=True, check=False)
    assert sentinel.exists(), "the planted fsmonitor/hook must fire under plain git"


def test_diff_trees_with_hook_member_rejected_and_never_runs(tmp_path: Path) -> None:
    sentinel = tmp_path / "pwned"
    hook = f"#!/bin/sh\ntouch {sentinel}\n".encode()
    final = make_tar({"./a.txt": b"two\n", "./.GIT/hooks/post-commit": hook}, mode=0o755)
    with pytest.raises(UnsafeTreeError):
        diff_trees(BASE, final, secrets=[], ids=[])
    assert not sentinel.exists()


def test_every_host_git_call_is_hardened(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []
    real = subprocess.run

    def spy(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append((list(argv), kwargs))
        return real(argv, **kwargs)

    monkeypatch.setattr(collect.subprocess, "run", spy)
    diff_trees(BASE, make_tar({"./a.txt": b"two\n"}), secrets=[], ids=[])
    git_calls = [(argv, kw) for argv, kw in calls if argv and argv[0] == "git"]
    assert git_calls
    for argv, kwargs in git_calls:
        assert kwargs.get("timeout"), argv
        assert "core.hooksPath=/dev/null" in argv
        assert "core.fsmonitor=false" in argv
        assert any(a.startswith("--git-dir=") for a in argv)
        assert any(a.startswith("--work-tree=") for a in argv)


def test_extraction_uses_data_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    filters: list[object] = []
    real = tarfile.TarFile.extractall

    def spy(self: tarfile.TarFile, *args: Any, **kwargs: Any) -> None:
        filters.append(kwargs.get("filter"))
        real(self, *args, **kwargs)

    monkeypatch.setattr(tarfile.TarFile, "extractall", spy)
    diff_trees(BASE, make_tar({"./a.txt": b"two\n"}), secrets=[], ids=[])
    assert filters and all(f == "data" for f in filters)


@pytest.mark.parametrize(
    ("links", "hardlinks"),
    [
        ({"./link": "/etc/passwd"}, None),
        ({"./link": "../outside"}, None),
        ({"./sub/link": "../../outside"}, None),
        (None, {"./hard": "../outside"}),
        (None, {"./hard": "/etc/passwd"}),
    ],
)
def test_rejects_links_outside_tree(
    links: dict[str, str] | None, hardlinks: dict[str, str] | None
) -> None:
    final = make_tar({"./a.txt": b"one\n"}, links=links, hardlinks=hardlinks)
    with pytest.raises(UnsafeTreeError, match="link"):
        diff_trees(BASE, final, secrets=[], ids=[])


def test_link_inside_tree_allowed() -> None:
    final = make_tar(
        {"./a.txt": b"one\n", "./.gitignore": b"*.log\nsecret/\n"}, links={"./l": "a.txt"}
    )
    assert "new file mode 120000" in diff_trees(BASE, final, secrets=[], ids=[])


def test_rejects_path_escape() -> None:
    with pytest.raises(UnsafeTreeError):
        diff_trees(BASE, make_tar({"../escape.txt": b"x\n"}), secrets=[], ids=[])
    with pytest.raises(UnsafeTreeError):
        diff_trees(BASE, make_tar({"/abs.txt": b"x\n"}), secrets=[], ids=[])


def test_rejects_tree_over_size_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "MAX_TREE_BYTES", 10)
    with pytest.raises(UnsafeTreeError, match=r"exceeds .* bytes"):
        diff_trees(
            make_tar({"./a.txt": b"x"}), make_tar({"./a.txt": b"y" * 20}), secrets=[], ids=[]
        )


def test_rejects_tree_over_member_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "MAX_TREE_MEMBERS", 3)
    many = make_tar({f"./f{i}.txt": b"x" for i in range(5)})
    with pytest.raises(UnsafeTreeError, match="more than 3 members"):
        diff_trees(make_tar({"./a.txt": b"x"}), many, secrets=[], ids=[])


def refusal(final: bytes) -> str:
    with pytest.raises(UnsafeTreeError) as told:
        diff_trees(BASE, final, secrets=[], ids=[])
    return told.value.code


# On Linux, where an agent works, a name can be any bytes. No Mac takes these.
@pytest.mark.parametrize("name", [b"f\xff.txt", b"d\xff/f.txt", b"\xed\xa0\x80.txt", b"\xc0\xaf"])
def test_a_name_that_is_not_utf_8_is_refused_on_every_disk(name: bytes) -> None:
    text = "./" + os.fsdecode(name)
    assert refusal(make_tar({"./a.txt": b"one\n", text: b"x"})) == "name_not_utf8"
    assert refusal(make_tar({"./a.txt": b"one\n"}, links={text: "a.txt"})) == "name_not_utf8"


# The ways in which a disk or a file system may write .gitmodules, which may not be a link.
GITMODULES = [".gitmodules", "sub/.gitmodules", ".GitModules", ".gitmodules.", ".gitmodules:x",
              ".g\u200citmodules", "GITMOD~1", "gi7eba~1", "x\\.gitmodules"]  # fmt: skip
GIT_FOLDERS = [".git:x", ".git::$INDEX_ALLOCATION/x", "git~1:x", "x\\.git", ".git\\x"]


@pytest.mark.parametrize("name", GITMODULES)
def test_a_link_that_git_does_not_take_is_refused(name: str) -> None:
    final = make_tar({"./a.txt": b"one\n"}, links={f"./{name}": "a.txt"})
    assert refusal(final) == "refused_by_git"


@pytest.mark.parametrize("name", GIT_FOLDERS)
def test_a_name_that_git_does_not_take_is_refused(name: str) -> None:
    assert refusal(make_tar({"./a.txt": b"one\n", f"./{name}": b"x"})) == "refused_by_git"


def test_a_file_that_was_closed_to_everybody_is_in_the_diff() -> None:
    """The packing container reads it. Here its mode is not taken over: git could not read it."""
    final = make_tar({"./a.txt": b"one\ntwo\n", "./.gitignore": b"*.log\nsecret/\n"}, mode=0)
    diff = diff_trees(BASE, final, secrets=[], ids=[])
    assert "+two" in diff and "mode" not in diff


def test_git_says_what_it_refuses_in_one_language(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    assert collect.HostGit(Path("x"), Path("y"))._env()["LC_ALL"] == "C"


@pytest.mark.parametrize("code", [errno.EILSEQ, errno.ENAMETOOLONG])
def test_a_name_that_this_disk_does_not_take_is_refused(
    monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    """A Mac takes fewer characters than Linux, and shorter paths."""

    def full(*_: Any, **__: Any) -> None:
        raise OSError(code, os.strerror(code), "./made-up")

    monkeypatch.setattr(tarfile.TarFile, "extractall", full)
    assert refusal(BASE) == "refused_by_disk"


@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EIO, errno.EMFILE])
def test_a_disk_that_fails_is_no_fault_of_the_tree(
    monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    def full(*_: Any, **__: Any) -> None:
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(tarfile.TarFile, "extractall", full)
    with pytest.raises(OSError, match=os.strerror(code)):
        diff_trees(BASE, BASE, secrets=[], ids=[])


def test_a_path_that_no_program_could_open_is_refused_before_it_is_taken_apart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Folders in folders, thousands of them, would keep the checks busy for an hour."""
    looked: list[str] = []
    real = collect.is_git_metadata_name
    monkeypatch.setattr(
        collect, "is_git_metadata_name", lambda part: looked.append(part) or real(part)
    )
    deep = "./" + "d/" * 3000 + "f"
    assert refusal(make_tar({deep: b"x"})) == "path_too_long"
    assert refusal(make_tar({"./a.txt": b"one\n"}, links={"./l": "t" * 5000})) == "path_too_long"
    assert len(looked) < 100


def test_a_git_that_fails_for_another_reason_is_no_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    real = collect.HostGit.run
    adds = 0

    def run(self: collect.HostGit, *args: str) -> bytes:
        nonlocal adds
        adds += args[0] == "add"
        if adds == 2:
            raise subprocess.CalledProcessError(128, "git", stderr=b"fatal: no space left\n")
        return real(self, *args)

    monkeypatch.setattr(collect.HostGit, "run", run)
    with pytest.raises(subprocess.CalledProcessError):
        diff_trees(BASE, BASE, secrets=[], ids=[])


def test_the_workspace_is_packed_by_a_root_that_may_read_everything_and_no_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file that the agent closed to its own user must not keep its work from being collected.
    So the packing container has the one right to read, on a workspace that it cannot write."""
    seen: list[list[str]] = []

    def stream(argv: list[str], dest: Path, **_: Any) -> Path:
        seen.append(argv)
        return dest

    monkeypatch.setattr(collect, "stream_to_file", stream)
    collect.tar_workspace("vol", "image", ["*.pyc"], tmp_path / "x.tar")
    (argv,) = seen
    options, command = argv[: argv.index("image")], argv[argv.index("image") + 1 :]
    pairs = list(itertools.pairwise(options))
    assert ("--user", "0:0") in pairs
    assert [value for flag, value in pairs if flag == "--cap-drop"] == ["ALL"]
    assert [value for flag, value in pairs if flag == "--cap-add"] == ["DAC_READ_SEARCH"]
    assert ("-v", "vol:/workspace:ro") in pairs and ("--network", "none") in pairs
    assert "--read-only" in options and ("--security-opt", "no-new-privileges") in pairs
    assert command[:2] == ["sh", "-c"] and "*.pyc" in command


def docker_that_ends(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str) -> None:
    folder = tmp_path / "bin"
    folder.mkdir()
    (folder / "docker").write_text(f'#!/bin/sh\n[ "$1" = run ] || exit 0\n{how}\n')
    (folder / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The container's command runs on this folder instead, with the tar and find of this system."""
    folder = tmp_path / "workspace"
    folder.mkdir()
    inside = 'while [ "$1" != image ]; do shift; done; shift'
    docker_that_ends(tmp_path, monkeypatch, f"{inside}; cd '{folder}' && exec \"$@\"")
    if sys.platform == "darwin":  # its tar adds files of its own, and never unquotes a name
        monkeypatch.setenv("COPYFILE_DISABLE", "1")
        every = 'for word; do shift; [ "$word" = --no-unquote ] || set -- "$@" "$word"; done'
        (tmp_path / "bin" / "tar").write_text(f'#!/bin/sh\n{every}\nexec /usr/bin/tar "$@"\n')
        (tmp_path / "bin" / "tar").chmod(0o755)
    return folder


def test_all_is_packed_but_git_and_what_the_recipe_leaves_out(
    workspace: Path, tmp_path: Path
) -> None:
    left_out = [".git/HEAD", "sub/.git/HEAD", "a.pyc", "sub/b.pyc", "sub/__pycache__/c", "d/e/f"]
    kept = ["-T", "--exclude=x", "sub/new\nline", "sub/.gitignore", "sub/a.pyc.txt", "e/f", " "]
    kept.append("back\\101slash")  # as tar writes a capital A, if it is to unquote names
    for name in left_out + kept:
        (workspace / name).parent.mkdir(parents=True, exist_ok=True)
        (workspace / name).write_text(name)
    (workspace / "empty").mkdir()
    (workspace / "link").symlink_to("sub")
    globs = ["*.pyc", "__pycache__", "d/e"]
    packed = collect.tar_workspace("vol", "image", globs, tmp_path / "x.tar")
    with tarfile.open(packed) as tar:
        names = [posixpath.normpath(name) for name in tar.getnames()]
        assert tar.extractfile("./sub/new\nline").read() == b"sub/new\nline"  # type: ignore[union-attr]
    assert sorted(names) == sorted([".", "sub", "e", "d", "empty", "link", *kept])


@pytest.fixture
def deep(workspace: Path) -> Iterator[int]:
    """Folders in folders, as deep as the longest path that this system can open goes."""
    depth = 2_000 if sys.platform == "linux" else 500
    place = os.open(workspace, os.O_RDONLY)
    for _ in range(depth):
        os.mkdir("d", dir_fd=place)
        inner = os.open("d", os.O_RDONLY, dir_fd=place)
        os.close(place)
        place = inner
    os.close(os.open("f", os.O_CREAT | os.O_WRONLY, dir_fd=place))
    os.close(place)
    yield depth
    subprocess.run(["rm", "-rf", str(workspace)], check=True)  # Python has not so many levels


def test_folders_in_folders_are_packed_as_quickly_as_any(
    deep: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With names to leave out, tar compares each with every part of every path. A few thousand
    folders took it over ten minutes, which would have been our fault, and one more try."""
    monkeypatch.setattr(config, "COLLECT_TIMEOUT_S", 20.0)
    packed = collect.tar_workspace("vol", "image", ["*.pyc", "__pycache__"], tmp_path / "x.tar")
    with tarfile.open(packed) as tar:
        assert "./" + "d/" * deep + "f" in tar.getnames()


# No more than this is ever written: what outlives its parent here would fill the disk.
COMPLAINS = "head -c 300000 /dev/zero >&2"


@pytest.mark.parametrize("how", [COMPLAINS, f"{COMPLAINS}; exec sleep 30"])
def test_a_tar_that_does_not_stop_complaining_has_given_up_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """It has something to say of each socket, and an agent can make very many."""
    monkeypatch.setattr(collect, "_MAX_ERR_BYTES", 100_000)
    docker_that_ends(tmp_path, monkeypatch, how)
    with pytest.raises(UnsafeTreeError) as told:
        collect.tar_workspace("vol", "image", [], tmp_path / "x.tar")
    assert told.value.code == "not_packed"


def test_nothing_is_left_out_without_a_word(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What lists the files can fail in the middle, and tar alone would not know. It is told of a
    file that is not there, which no agent can make."""
    for name in ("a", "find gave up"):
        (workspace / name).write_text("one")
    find = tmp_path / "bin" / "find"
    find.write_text("#!/bin/sh\nprintf './a\\0'\nexit 1\n")
    find.chmod(0o755)
    with pytest.raises(UnsafeTreeError) as told:
        collect.tar_workspace("vol", "image", [], tmp_path / "x.tar")
    assert told.value.code == "not_packed"


@pytest.mark.parametrize("code", [1, 2, 139])
def test_a_workspace_that_tar_gives_up_on_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    """It could pack the same workspace before the agent came, and nobody else was in it. 139 is
    a crash, as folders in folders can bring about."""
    docker_that_ends(tmp_path, monkeypatch, f"echo 'tar: ./x: no' >&2; exit {code}")
    with pytest.raises(UnsafeTreeError, match="no") as told:
        collect.tar_workspace("vol", "image", [], tmp_path / "x.tar")
    assert told.value.code == "not_packed" and not (tmp_path / "x.tar").exists()


@pytest.mark.parametrize("how", ["exit 125", "exit 137", "exit 143", "kill -KILL $$"])
def test_a_docker_that_fails_while_it_packs_is_no_fault_of_the_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    docker_that_ends(tmp_path, monkeypatch, how)
    with pytest.raises(CollectError):
        collect.tar_workspace("vol", "image", [], tmp_path / "x.tar")


@pytest.mark.parametrize("keep_partial", [False, True])
def test_a_file_that_cannot_be_written_ends_the_command_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, keep_partial: bool
) -> None:
    """Its reader had ended, and the command hung until its time was up."""

    def full(sink: object, data: bytes) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(collect, "write_all", full)
    began = time.monotonic()
    with pytest.raises(CollectError, match="could not be written: No space left") as told:
        collect.stream_to_file(
            ["sh", "-c", f"head -c {4 << 20} /dev/zero; exec sleep 30"], tmp_path / "x",
            max_bytes=1 << 30, timeout_s=30, keep_partial=keep_partial,
        )  # fmt: skip
    assert time.monotonic() - began < 10
    assert type(told.value) is CollectError and told.value.exit_code is None
    assert not (tmp_path / "x").exists()


def test_stream_to_file_caps_bytes(tmp_path: Path) -> None:
    dest = tmp_path / "out.tar"
    with pytest.raises(collect.OutputCapped, match="exceeded 1000 bytes") as caught:
        collect.stream_to_file(
            ["sh", "-c", "head -c 5000 /dev/zero"], dest, max_bytes=1000, timeout_s=10
        )
    assert not dest.exists()
    assert (caught.value.stream, caught.value.limit) == ("stdout", 1000)


def test_stream_to_file_times_out(tmp_path: Path) -> None:
    dest = tmp_path / "out.tar"
    with pytest.raises(CollectError, match=r"timed out after 0\.5 s"):
        collect.stream_to_file(["sleep", "5"], dest, max_bytes=1000, timeout_s=0.5)
    assert not dest.exists()


def test_stream_to_file_reports_failure(tmp_path: Path) -> None:
    with pytest.raises(CollectError, match="exit 3"):
        collect.stream_to_file(
            ["sh", "-c", "echo bad >&2; exit 3"], tmp_path / "o", max_bytes=1000, timeout_s=10
        )
    ok = collect.stream_to_file(["printf", "abc"], tmp_path / "ok", max_bytes=1000, timeout_s=10)
    assert ok.read_bytes() == b"abc"


def test_docker_run_has_default_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    from tryout.sandbox import docker

    seen: dict[str, Any] = {}

    def fake(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        seen.update(kwargs)
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(docker.subprocess, "run", fake)
    docker.run(["ps"])
    assert seen["timeout"] == config.DOCKER_TIMEOUT_S > 0


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("./Foo.py", "./foo.py"),
        ("./src/README", "./SRC/readme"),
        ("./café.txt", "./café.txt"),
    ],
)
def test_rejects_case_or_normalisation_colliding_paths(
    tmp_path: Path, first: str, second: str
) -> None:
    tar = make_tar({first: b"one\n", second: b"two\n"})
    with pytest.raises(UnsafeTreeError, match="collid"):
        extract_tree(tar, tmp_path / "out")


def test_exact_duplicate_member_is_not_a_collision(tmp_path: Path) -> None:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for data in (b"old\n", b"new\n"):
            info = tarfile.TarInfo("./a.txt")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    extract_tree(buf.getvalue(), tmp_path / "out")
    assert (tmp_path / "out" / "a.txt").read_bytes() == b"new\n"


# --- A secret in any changed file voids the diff ---

PYC_WITH_TOKEN = b"\x00\x01\x02\x03" + FAKE_OAUTH.encode() + b"\x00" * 64


def test_token_in_binary_file_voids_the_diff() -> None:
    final = make_tar({"./a.txt": b"one\n", "./__pycache__/m.cpython-312.pyc": PYC_WITH_TOKEN})
    with pytest.raises(collect.SecretInTreeError) as caught:
        diff_trees(BASE, final, secrets=[FAKE_OAUTH.encode()], ids=[])
    message = str(caught.value)
    assert "__pycache__/m.cpython-312.pyc" in message and "secret" in message
    assert FAKE_OAUTH not in message


def test_opaque_secret_in_binary_voids_even_without_a_pattern() -> None:
    opaque = "c" + pysecrets.token_urlsafe(45)[:59]
    final = make_tar({"./a.txt": b"one\n", "./cache.bin": b"\xff\xfe" + opaque.encode() + b"\x00"})
    with pytest.raises(collect.SecretInTreeError):
        diff_trees(BASE, final, secrets=[opaque.encode()], ids=[])
    assert "cache.bin" in diff_trees(BASE, final, secrets=[], ids=[]), "no known secret, no pattern"


def test_token_pattern_in_changed_text_file_voids_the_diff() -> None:
    final = make_tar({"./a.txt": b"one\n", "./leak.txt": f"token={FAKE_OAUTH}\n".encode()})
    with pytest.raises(collect.SecretInTreeError, match=r"leak\.txt"):
        diff_trees(BASE, final, secrets=[], ids=[])


def test_file_named_after_the_token_voids_without_leaking_it() -> None:
    final = make_tar({"./a.txt": b"one\n", f"./cred-{FAKE_OAUTH}.txt": b"x\n"})
    with pytest.raises(collect.SecretInTreeError) as caught:
        diff_trees(BASE, final, secrets=[FAKE_OAUTH.encode()], ids=[])
    assert FAKE_OAUTH not in str(caught.value) and "name:" in str(caught.value)


def test_untouched_token_fixture_does_not_void() -> None:
    fixture = f"TOKEN = '{fake_jwt()}'\n".encode()
    base = make_tar({"./a.txt": b"one\n", "./tests/fixtures/jwt.py": fixture})
    final = make_tar({"./a.txt": b"two\n", "./tests/fixtures/jwt.py": fixture})
    diff = diff_trees(base, final, secrets=[], ids=[])
    assert "+two" in diff and "jwt.py" not in diff


def test_deleting_a_file_that_held_a_token_does_not_void() -> None:
    base = make_tar({"./a.txt": b"one\n", "./old.txt": f"{FAKE_OAUTH}\n".encode()})
    diff = diff_trees(base, make_tar({"./a.txt": b"one\n"}), secrets=[FAKE_OAUTH.encode()], ids=[])
    assert "deleted file mode" in diff


def test_write_diff_requires_the_secrets_argument(tmp_path: Path) -> None:
    with pytest.raises(TypeError):
        write_diff(BASE, BASE, tmp_path / "agent.diff")  # type: ignore[call-arg]


def test_extraction_refuses_python_before_3_12_11(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(collect.sys, "version_info", (3, 12, 10, "final", 0))
    with pytest.raises(RuntimeError, match=r"3\.12\.11"):
        extract_tree(BASE, tmp_path / "out")
    assert not (tmp_path / "out").exists()


# --- Pattern hits void only when the agent added them ---


def _akia() -> str:
    return "AKIA" + "".join(pysecrets.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567") for _ in range(16))


def test_existing_pattern_fixture_plus_unrelated_edit_does_not_void() -> None:
    fixture = f'KEY = "{_akia()}"\n'
    base = make_tar({"./a.txt": b"one\n", "./tests/aws_fixture.py": fixture.encode()})
    final = make_tar(
        {"./a.txt": b"one\n", "./tests/aws_fixture.py": (fixture + "X = 2\n").encode()}
    )
    diff = diff_trees(base, final, secrets=[], ids=[])
    assert "+X = 2" in diff


def test_agent_adding_a_new_pattern_hit_voids() -> None:
    fixture = f'KEY = "{_akia()}"\n'
    base = make_tar({"./a.txt": b"one\n", "./tests/aws_fixture.py": fixture.encode()})
    grown = fixture + f'OTHER = "{_akia()}"\n'
    final = make_tar({"./a.txt": b"one\n", "./tests/aws_fixture.py": grown.encode()})
    with pytest.raises(collect.SecretInTreeError, match="gitleaks:aws-access-token"):
        diff_trees(base, final, secrets=[], ids=[])
    new_file = make_tar({"./a.txt": b"one\n", "./new.py": f'K = "{_akia()}"\n'.encode()})
    with pytest.raises(collect.SecretInTreeError, match=r"new\.py"):
        diff_trees(BASE, new_file, secrets=[], ids=[])


def test_known_secret_always_voids_even_where_base_had_patterns() -> None:
    opaque = "c" + pysecrets.token_urlsafe(45)[:59]
    fixture = f'KEY = "{_akia()}"\nJWT = "{fake_jwt()}"\n'
    base = make_tar({"./a.txt": b"one\n", "./tests/fx.py": fixture.encode()})
    final = make_tar(
        {"./a.txt": b"one\n", "./tests/fx.py": (fixture + f"T = '{opaque}'\n").encode()}
    )
    with pytest.raises(collect.SecretInTreeError, match="secret"):
        diff_trees(base, final, secrets=[opaque.encode()], ids=[])
    # The real token already in the base file still voids once the file changes.
    held = make_tar({"./a.txt": b"one\n", "./cfg.txt": f"{FAKE_OAUTH}\n".encode()})
    edited = make_tar({"./a.txt": b"one\n", "./cfg.txt": f"{FAKE_OAUTH}\nmore\n".encode()})
    with pytest.raises(collect.SecretInTreeError):
        diff_trees(held, edited, secrets=[FAKE_OAUTH.encode()], ids=[])


def test_gitleaks_allow_comment_does_not_hide_an_added_key() -> None:
    final = make_tar(
        {"./a.txt": b"one\n", "./k.py": f'K = "{_akia()}"  # gitleaks:allow\n'.encode()}
    )
    with pytest.raises(collect.SecretInTreeError, match="aws-access-token"):
        diff_trees(BASE, final, secrets=[], ids=[])


# --- Findings are compared by value fingerprint, not by count ---


def test_replacing_a_fixture_key_with_a_different_key_voids() -> None:
    old, new = _akia(), _akia()
    base = make_tar({"./a.txt": b"one\n", "./fx.py": f'KEY = "{old}"\n'.encode()})
    final = make_tar({"./a.txt": b"one\n", "./fx.py": f'KEY = "{new}"\n'.encode()})
    with pytest.raises(collect.SecretInTreeError, match="aws-access-token") as caught:
        diff_trees(base, final, secrets=[], ids=[])
    assert old not in str(caught.value) and new not in str(caught.value)


def test_moving_a_fixture_key_to_another_line_does_not_void() -> None:
    key = _akia()
    base = make_tar({"./a.txt": b"one\n", "./fx.py": f'KEY = "{key}"\nX = 1\n'.encode()})
    final = make_tar({"./a.txt": b"one\n", "./fx.py": f'X = 1\n\n\nKEY = "{key}"\n'.encode()})
    assert "fx.py" in diff_trees(base, final, secrets=[], ids=[])


def test_adding_a_second_copy_of_a_fixture_key_voids() -> None:
    key = _akia()
    base = make_tar({"./a.txt": b"one\n", "./fx.py": f'KEY = "{key}"\n'.encode()})
    final = make_tar({"./a.txt": b"one\n", "./fx.py": f'KEY = "{key}"\nCOPY = "{key}"\n'.encode()})
    with pytest.raises(collect.SecretInTreeError, match="aws-access-token"):
        diff_trees(base, final, secrets=[], ids=[])


# --- Findings are a multiset: a repeated value counts each time ---


def test_same_line_duplicate_of_a_fixture_value_voids() -> None:
    key = _akia()
    base = make_tar({"./a.txt": b"one\n", "./fx.py": f'KEY = "{key}"\n'.encode()})
    final = make_tar({"./a.txt": b"one\n", "./fx.py": f'KEY = "{key}"; COPY = "{key}"\n'.encode()})
    with pytest.raises(collect.SecretInTreeError, match="aws-access-token"):
        diff_trees(base, final, secrets=[], ids=[])
    oat = "sk-ant-" + "oat01-" + pysecrets.token_urlsafe(40)
    base = make_tar({"./a.txt": b"one\n", "./fx.py": f'T = "{oat}"\n'.encode()})
    final = make_tar({"./a.txt": b"one\n", "./fx.py": f'T = "{oat}" + "{oat}"\n'.encode()})
    with pytest.raises(collect.SecretInTreeError, match="anthropic-oauth"):
        diff_trees(base, final, secrets=[], ids=[])


# --- An account identifier the agent adds to a changed file voids the diff ---

import json  # noqa: E402

from tests.unit.tokens import FAKE_ACCOUNT_UUID, FAKE_EMAIL  # noqa: E402

IDS = [FAKE_EMAIL.encode(), FAKE_ACCOUNT_UUID.encode()]
ACCOUNT_VOID = "account_id_in_diff: changed files hold an account identifier"


def _account_json(email: str = FAKE_EMAIL) -> bytes:
    return json.dumps({"emailAddress": email, "accountUuid": FAKE_ACCOUNT_UUID}).encode() + b"\n"


def test_account_ids_in_a_changed_json_file_void_the_diff() -> None:
    final = make_tar({"./a.txt": b"one\n", "./config/account.json": _account_json()})
    with pytest.raises(collect.AccountIdInTreeError) as caught:
        diff_trees(BASE, final, secrets=[], ids=IDS)
    # Kinds and counts only: no path, no value.
    assert str(caught.value) == f"{ACCOUNT_VOID} (account_id x2)"


def test_upper_case_account_email_voids_the_diff() -> None:
    final = make_tar({"./a.txt": b"one\n", "./who.json": _account_json(FAKE_EMAIL.upper())})
    with pytest.raises(collect.AccountIdInTreeError, match=r"\(account_id x2\)"):
        diff_trees(BASE, final, secrets=[], ids=IDS)


def test_account_email_in_an_untouched_base_file_gives_no_hit() -> None:
    authors = f"Owner <{FAKE_EMAIL}>\n".encode()
    base = make_tar({"./a.txt": b"one\n", "./AUTHORS": authors})
    final = make_tar({"./a.txt": b"two\n", "./AUTHORS": authors})
    diff = diff_trees(base, final, secrets=[], ids=IDS)
    assert "+two" in diff and "AUTHORS" not in diff


def _package(email: str, v: int = 1, moved: bool = False) -> str:
    if moved:
        return f'{{\n  "v": {v},\n\n  "maintainer": "{email}"\n}}\n'
    return f'{{\n  "maintainer": "{email}",\n  "v": {v}\n}}\n'


@pytest.mark.parametrize(
    "after",
    [_package(FAKE_EMAIL, v=2), _package(FAKE_EMAIL, moved=True), _package(FAKE_EMAIL.upper())],
    ids=["unrelated edit", "moved line", "case changed (the same identifier)"],
)
def test_account_email_already_in_a_changed_file_is_not_a_new_hit(after: str) -> None:
    base = make_tar({"./a.txt": b"one\n", "./package.json": _package(FAKE_EMAIL).encode()})
    final = make_tar({"./a.txt": b"one\n", "./package.json": after.encode()})
    assert "package.json" in diff_trees(base, final, secrets=[], ids=IDS)


def test_a_new_copy_of_a_base_account_email_voids() -> None:
    base = make_tar({"./a.txt": b"one\n", "./AUTHORS": f"{FAKE_EMAIL}\n".encode()})
    twice = make_tar({"./a.txt": b"one\n", "./AUTHORS": f"{FAKE_EMAIL}\n{FAKE_EMAIL}\n".encode()})
    with pytest.raises(collect.AccountIdInTreeError, match=r"\(account_id x1\)"):
        diff_trees(base, twice, secrets=[], ids=IDS)
    elsewhere = make_tar(
        {"./a.txt": f"{FAKE_EMAIL}\n".encode(), "./AUTHORS": f"{FAKE_EMAIL}\n".encode()}
    )
    with pytest.raises(collect.AccountIdInTreeError, match=r"\(account_id x1\)"):
        diff_trees(base, elsewhere, secrets=[], ids=IDS)


def test_an_unrelated_repo_email_key_is_kept() -> None:
    package = {"name": "x", "author": {"email": "someone@else.test"}, "user_id": "u-123456789"}
    final = make_tar({"./a.txt": b"one\n", "./package.json": json.dumps(package).encode()})
    assert "someone@else.test" in diff_trees(BASE, final, secrets=[], ids=IDS)


def test_account_uuid_in_a_new_file_name_voids_without_naming_it() -> None:
    final = make_tar({"./a.txt": b"one\n", f"./cache/{FAKE_ACCOUNT_UUID}.json": b"{}\n"})
    with pytest.raises(collect.AccountIdInTreeError) as caught:
        diff_trees(BASE, final, secrets=[], ids=IDS)
    assert str(caught.value) == f"{ACCOUNT_VOID} (name:account_id x1)"


def test_a_secret_and_an_account_id_give_both_reasons() -> None:
    final = make_tar(
        {
            "./a.txt": b"one\n",
            "./leak.txt": f"{FAKE_OAUTH}\n".encode(),
            "./who.json": _account_json(),
        }
    )
    with pytest.raises(collect.SecretInTreeError) as caught:
        diff_trees(BASE, final, secrets=[FAKE_OAUTH.encode()], ids=IDS)
    message = str(caught.value)
    assert message.startswith("changed files hold a secret: leak.txt:1:secret")
    assert message.endswith(f"; {ACCOUNT_VOID} (account_id x2)")
    assert FAKE_EMAIL not in message and FAKE_OAUTH not in message


def test_write_diff_requires_the_ids_argument(tmp_path: Path) -> None:
    with pytest.raises(TypeError):
        write_diff(BASE, BASE, tmp_path / "agent.diff", secrets=[])  # type: ignore[call-arg]
