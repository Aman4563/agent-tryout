import subprocess
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from tests.unit.gitutil import commit_all, git, git_env
from tests.unit.hostile import INPUTS, SIZES
from tests.unit.prs import recipe
from tryout import config
from tryout.mine import split
from tryout.mine.split import (
    DiffError,
    UnsafeDiffError,
    added_lines,
    gold_diff,
    line_counts,
    parse_diff_files,
    split_diff,
)
from tryout.sandbox.workspace import mirror


def section(path: str, line: str = "x = 1") -> str:
    return (
        f"diff --git a/{path} b/{path}\nindex 1..2 100644\n--- a/{path}\n+++ b/{path}\n"
        f"@@ -1 +1 @@\n-old\n+{line}\n"
    )


def raw_section(
    token_a: str, token_b: str, extra: str = "old mode 100644\nnew mode 100755\n"
) -> str:
    return f"diff --git {token_a} {token_b}\n{extra}"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A repo whose last commit renames, edits, deletes and adds files, a binary one too."""
    monkeypatch.setattr(config, "MIRRORS", tmp_path / "mirrors")
    root = tmp_path / "src"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    (root / "src/click").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "src/click/old name.py").write_text("".join(f"line {i}\n" for i in range(30)))
    (root / "src/click/gone.py").write_text("gone\n")
    (root / "src/click/caf\u00e9.py").write_bytes(b"a\r\nb\x0cc\r\nno newline")
    (root / "src/click/run.sh").write_text("run\n")
    (root / "tests/data.bin").write_bytes(bytes(range(256)))
    (root / "tests/test_a.py").write_text("a\n")
    commit_all(root, "base")
    (root / "src/click/old name.py").rename(root / "src/click/new name.py")
    with (root / "src/click/new name.py").open("a") as handle:
        handle.write("line 30\n")
    (root / "src/click/gone.py").unlink()
    (root / "src/click/caf\u00e9.py").write_bytes(b"a\r\nb\x0cc\xe2\x80\xa8d\r\n")
    (root / "src/click/run.sh").chmod(0o755)
    (root / "src/click/empty.py").write_text("")
    (root / "tests/data.bin").write_bytes(bytes(reversed(range(256))))
    (root / "tests/test_a.py").write_text("b\n")
    (root / 'tests/odd "q".py').write_text("q\n")
    commit_all(root, "fix")
    mirror("o/r", str(root))
    return root


def test_split_click_testing_py_is_ambiguous_without_override() -> None:
    diff = section("src/click/testing.py") + section("tests/test_testing.py")
    result = split_diff(diff, recipe())
    assert result.ambiguous == ["src/click/testing.py"]
    assert result.code_patch == ""
    settled = split_diff(diff, recipe(split_overrides={"src/click/testing.py": "code"}))
    assert settled.ambiguous == []
    assert settled.code_patch == section("src/click/testing.py")
    assert settled.test_patch == section("tests/test_testing.py")


def test_other_ambiguous_paths() -> None:
    names = ["docs/Testing.md", "src/click/inspect.py"]
    assert split_diff("".join(map(section, names)), recipe()).ambiguous == names
    inside = recipe(test_globs=["**/test_*.py"])
    assert split_diff(section("src/click/test_x.py"), inside).ambiguous == ["src/click/test_x.py"]
    # Only the name counts, and a root is whole path segments.
    assert split_diff(section("contest/a.py"), recipe()).ambiguous == []
    assert split_diff(section("src/click2/test_x.py"), inside).ambiguous == []


def test_a_rename_between_code_and_tests_is_ambiguous() -> None:
    diff = (
        "diff --git a/src/click/a.py b/tests/a.py\nsimilarity index 100%\n"
        "rename from src/click/a.py\nrename to tests/a.py\n"
    )
    assert split_diff(diff, recipe()).ambiguous == ["tests/a.py"]
    settled = split_diff(diff, recipe(split_overrides={"tests/a.py": "test"}))
    assert settled.test_patch == diff


def test_split_patches_apply(repo: Path, tmp_path: Path) -> None:
    base, diff = gold_diff("o/r", git(repo, "rev-parse", "HEAD").strip())
    assert base == git(repo, "rev-parse", "HEAD^").strip()
    files = parse_diff_files(diff)
    assert "".join(f.text for f in files) == diff
    assert {(f.old_path, f.path) for f in files} == {
        ("src/click/old name.py", "src/click/new name.py"),
        ("src/click/gone.py", "src/click/gone.py"),
        ("src/click/caf\u00e9.py", "src/click/caf\u00e9.py"),
        ("src/click/run.sh", "src/click/run.sh"),
        (None, "src/click/empty.py"),
        ("tests/data.bin", "tests/data.bin"),
        ("tests/test_a.py", "tests/test_a.py"),
        (None, 'tests/odd "q".py'),
    }
    assert [f.path for f in files if f.is_binary] == ["tests/data.bin"]
    result = split_diff(diff, recipe())
    assert not result.ambiguous
    git(repo, "checkout", "-q", base)
    for patch in (result.code_patch, result.test_patch):
        assert patch
        for args in (["--check"], ["--index"]):
            subprocess.run(
                ["git", "-C", str(repo), "apply", "--binary", *args],
                input=patch.encode(), check=True, env=git_env(),
            )  # fmt: skip
    assert git(repo, "write-tree") == git(repo, "rev-parse", "main^{tree}")


def test_gold_diff_ignores_the_machines_git_config(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sha = git(repo, "rev-parse", "HEAD").strip()
    plain = gold_diff("o/r", sha)
    custom = tmp_path / "gitconfig"
    custom.write_text(
        "[diff]\n\tnoprefix = true\n\trenames = false\n\texternal = false\n\tcontext = 0\n"
        "[color]\n\tui = always\n"
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(custom))
    monkeypatch.setenv("GIT_EXTERNAL_DIFF", "false")
    monkeypatch.setenv("GIT_DIFF_OPTS", "-u0")
    assert gold_diff("o/r", sha) == plain


@pytest.mark.parametrize("sha", ["--output=/tmp/x", "HEAD", "a" * 39, "A" * 40, "a" * 40 + "\n"])
def test_gold_diff_takes_only_a_full_sha(repo: Path, sha: str) -> None:
    with pytest.raises(ValueError, match="commit"):
        gold_diff("o/r", sha)


def test_gold_diff_refuses_text_that_is_not_utf8(repo: Path) -> None:
    (repo / "tests/latin.py").write_bytes(b"caf\xe9\n")
    commit_all(repo, "latin")
    mirror("o/r")
    with pytest.raises(DiffError):
        gold_diff("o/r", git(repo, "rev-parse", "HEAD").strip())


@pytest.mark.parametrize("change", ["rename", "delete", "add"])
def test_gold_diff_refuses_a_link_however_it_changes(repo: Path, change: str) -> None:
    link = repo / "docs"
    if change != "add":
        link.symlink_to("src/click/run.sh")
        commit_all(repo, "link")
    if change == "rename":
        link.rename(repo / "manual")
    elif change == "delete":
        link.unlink()
    else:
        link.symlink_to("src")
    commit_all(repo, "change")
    mirror("o/r")
    with pytest.raises(UnsafeDiffError):
        gold_diff("o/r", git(repo, "rev-parse", "HEAD").strip())


def test_gold_diff_has_a_size_limit(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(split, "MAX_DIFF_BYTES", 100)
    with pytest.raises(DiffError) as caught:
        gold_diff("o/r", git(repo, "rev-parse", "HEAD").strip())
    assert caught.value.reason == "diff_too_large"


@pytest.mark.parametrize(
    ("token_a", "token_b", "path"),
    [
        ("a/x b/x", "b/x b/x", "x b/x"),
        (r'"a/t\303\251\t\"\\.py"', r'"b/t\303\251\t\"\\.py"', 't\u00e9\t"\\.py'),
        ("a/ lead", "b/ lead", " lead"),
    ],
)
def test_paths_from_the_header(token_a: str, token_b: str, path: str) -> None:
    (parsed,) = parse_diff_files(raw_section(token_a, token_b))
    assert (parsed.old_path, parsed.path) == (path, path)


@pytest.mark.parametrize(
    "diff",
    [
        "hello\n",
        "\n" + section("a.py"),
        raw_section("a/x", "b/y"),
        raw_section('"a/x', 'b/x"'),
        raw_section(r'"a/\777"', r'"b/\777"'),
        raw_section(r'"a/\q"', r'"b/\q"'),
        raw_section(r'"a/\303"', r'"b/\303"'),
        "diff --git \n",
        "diff --git a/ b/\n",
        section("a.py").replace("+++ b/a.py", "+++ b/../b.py"),
        section("a.py").replace("--- a/a.py", "--- /etc/passwd"),
        "diff --git a/a b/b\nrename from a\n",
        "diff --git a/a b/b\nrename from ../../c\nrename to b\n",
        "diff --cc a.py\n",
    ],
)
def test_a_diff_git_would_not_write_is_refused(diff: str) -> None:
    with pytest.raises(DiffError):
        parse_diff_files(diff)


@pytest.mark.parametrize(
    "path",
    [
        "../x", "x/../../y", "x/..", "./x", "x//y", "/etc/passwd", "x/", "-rf", "--output=x",
        "x\ny", "x\x00y", "x\x1b[0m", "x\x7f", "x\u202ey", "x\u2028y", ".git/config", "a/.GIT/x",
        "a/.g\u200cit/x", "git~1/x", "a\\..\\b",
    ],
)  # fmt: skip
def test_unsafe_paths_are_refused(path: str) -> None:
    quoted = "".join(
        f"\\{b:03o}" if b < 32 or b > 126 or b in b'"\\' else chr(b) for b in path.encode()
    )
    rename = (
        f'diff --git "a/{quoted}" b/ok.py\nsimilarity index 100%\n'
        f'rename from "{quoted}"\nrename to ok.py\n'
    )
    for diff in (raw_section(f'"a/{quoted}"', f'"b/{quoted}"'), rename):
        parse_diff_files(diff)
        with pytest.raises(UnsafeDiffError):
            split_diff(diff, recipe())


@pytest.mark.parametrize(
    "head",
    [
        "new file mode 120000\n",
        "deleted file mode 120000\n",
        "old mode 100644\nnew mode 120000\n",
        "index 1..2 120000\n",
        "new file mode 160000\n",
        "index 1..2 160000\n",
    ],
)
def test_links_and_submodules_are_refused(head: str) -> None:
    with pytest.raises(UnsafeDiffError):
        split_diff(raw_section("a/x", "b/x", head), recipe())


def test_a_mode_in_the_content_is_not_a_mode() -> None:
    assert split_diff(section("a.py", "new file mode 120000"), recipe()).code_patch


def test_added_lines_are_told_by_position() -> None:
    diff = section("a.py", "++ b/c.py") + section("b.py", "+x")
    assert added_lines(diff) == ["++ b/c.py", "+x"]


def test_line_counts() -> None:
    diff = section("a.py", "b\n+-c\n-+d") + raw_section("a/x", "b/x")
    assert line_counts(diff) == {"a.py": (2, 2), "x": (0, 0)}


def test_empty_diff() -> None:
    assert parse_diff_files("") == []


DIFFS: dict[str, Callable[[int], str]] = {
    "headers": lambda n: ("diff --git a/x b/x\n" * n)[:n].rpartition("\n")[0] + "\n",
    "long path": lambda n: raw_section("a/" + "b/" * (n // 4), "b/" + "b/" * (n // 4)),
    "spaces": lambda n: raw_section("a/" + " b/" * (n // 6), "b/" + " b/" * (n // 6)),
    "quoted": lambda n: raw_section('"a/' + r"\303\251" * (n // 16) + '"',
                                    '"b/' + r"\303\251" * (n // 16) + '"'),
    "open quote": lambda n: 'diff --git "a/' + r"\"" * (n // 2) + "\n",
    "added": lambda n: section("a.py", "x\n+" * (n // 3)),
    "modes": lambda n: raw_section("a/x", "b/x", "index 1..2 100644\n" * (n // 18)),
}  # fmt: skip


@pytest.mark.parametrize("name", [*DIFFS, *INPUTS])
def test_hostile_diffs_are_fast_and_never_crash(name: str) -> None:
    took = []
    for size in SIZES:
        text = DIFFS[name](size) if name in DIFFS else section("a.py", INPUTS[name](size))
        start = time.thread_time()
        for diff in (text, INPUTS[name](size) if name in INPUTS else text):
            try:
                split_diff(diff, recipe())
                added_lines(diff)
            except DiffError:
                pass
        took.append(time.thread_time() - start)
    assert took[1] < 5.0
    assert took[1] < 3 * took[0] + 0.5
