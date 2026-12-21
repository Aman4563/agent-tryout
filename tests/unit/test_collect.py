import contextlib
import io
import subprocess
import tarfile
from pathlib import Path
from typing import Any

import pytest

from tryout import config
from tryout.sandbox import collect
from tryout.sandbox.collect import CollectError, UnsafeTreeError, diff_trees, extract_tree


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
    # Collection already drops the agent's .git (tar --exclude=.git), so the host never
    # reads it; ignored files are still collected by forced adds.
    final = make_tar(
        {
            "./a.txt": b"one\ntwo\n",
            "./.gitignore": b"*.log\nsecret/\n",
            "./new.log": b"hidden by gitignore\n",
            "./secret/x.py": b"print(1)\n",
        }
    )
    diff = diff_trees(BASE, final)
    assert "+two" in diff
    assert "new.log" in diff and "+hidden by gitignore" in diff
    assert "secret/x.py" in diff
    assert list(staging.iterdir()) == [], "diff_trees must clean up after itself"


def test_diff_trees_deletion_and_no_change() -> None:
    base = make_tar({"./a.txt": b"one\n", "./b.txt": b"gone\n"})
    assert diff_trees(base, base) == ""
    diff = diff_trees(base, make_tar({"./a.txt": b"one\n"}))
    assert "deleted file" in diff and "b.txt" in diff


def test_diff_trees_accepts_tar_files(tmp_path: Path) -> None:
    base, final = tmp_path / "base.tar", tmp_path / "final.tar"
    base.write_bytes(BASE)
    final.write_bytes(make_tar({"./a.txt": b"two\n", "./.gitignore": b"*.log\nsecret/\n"}))
    assert "+two" in diff_trees(base, final)


def test_diff_trees_detects_same_size_same_mtime_edit() -> None:
    # Hand-built tars carry mtime 0; on Linux the re-created file can also reuse the inode,
    # so a stat-only check would call it unchanged.
    base = make_tar({"./a.txt": b"one\n"})
    final = make_tar({"./a.txt": b"two\n"})
    diff = diff_trees(base, final)
    assert "-one" in diff and "+two" in diff


def test_diff_trees_ignores_tree_gitattributes() -> None:
    base = make_tar({"./a.txt": b"x\r\n"})
    final = make_tar({"./a.txt": b"x\r\ny\r\n", "./.gitattributes": b"* text=auto eol=lf\n"})
    diff = diff_trees(base, final)
    assert "+y\r\n" in diff


def test_diff_trees_binary_files_use_binary_patch() -> None:
    base = make_tar({"./a.bin": b"\x00\x01\x02"})
    final = make_tar({"./a.bin": b"\x00\x01\x03\xff"})
    assert "GIT binary patch" in diff_trees(base, final)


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
        diff_trees(BASE, final)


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
    diff = diff_trees(BASE, final)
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


def test_diff_trees_with_hook_member_rejected_and_never_runs(tmp_path: Path) -> None:
    sentinel = tmp_path / "pwned"
    hook = f"#!/bin/sh\ntouch {sentinel}\n".encode()
    final = make_tar({"./a.txt": b"two\n", "./.GIT/hooks/post-commit": hook}, mode=0o755)
    with pytest.raises(UnsafeTreeError):
        diff_trees(BASE, final)
    assert not sentinel.exists()


def test_every_host_git_call_is_hardened(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []
    real = subprocess.run

    def spy(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append((list(argv), kwargs))
        return real(argv, **kwargs)

    monkeypatch.setattr(collect.subprocess, "run", spy)
    diff_trees(BASE, make_tar({"./a.txt": b"two\n"}))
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
    diff_trees(BASE, make_tar({"./a.txt": b"two\n"}))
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
        diff_trees(BASE, final)


def test_link_inside_tree_allowed() -> None:
    final = make_tar(
        {"./a.txt": b"one\n", "./.gitignore": b"*.log\nsecret/\n"}, links={"./l": "a.txt"}
    )
    assert "new file mode 120000" in diff_trees(BASE, final)


def test_rejects_path_escape() -> None:
    with pytest.raises(UnsafeTreeError):
        diff_trees(BASE, make_tar({"../escape.txt": b"x\n"}))
    with pytest.raises(UnsafeTreeError):
        diff_trees(BASE, make_tar({"/abs.txt": b"x\n"}))


def test_rejects_tree_over_size_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "MAX_TREE_BYTES", 10)
    with pytest.raises(UnsafeTreeError, match=r"exceeds .* bytes"):
        diff_trees(make_tar({"./a.txt": b"x"}), make_tar({"./a.txt": b"y" * 20}))


def test_rejects_tree_over_member_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "MAX_TREE_MEMBERS", 3)
    many = make_tar({f"./f{i}.txt": b"x" for i in range(5)})
    with pytest.raises(UnsafeTreeError, match="more than 3 members"):
        diff_trees(make_tar({"./a.txt": b"x"}), many)


def test_stream_to_file_caps_bytes(tmp_path: Path) -> None:
    dest = tmp_path / "out.tar"
    with pytest.raises(CollectError, match="exceeded 1000 bytes"):
        collect.stream_to_file(
            ["sh", "-c", "head -c 5000 /dev/zero"], dest, max_bytes=1000, timeout_s=10
        )
    assert not dest.exists()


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
