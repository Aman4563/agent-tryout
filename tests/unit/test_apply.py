"""What of an agent's change is applied for grading: by the paths git writes, not by the text."""

from __future__ import annotations

import io
import subprocess
from pathlib import Path

import pytest

from tests.unit.prs import recipe
from tests.unit.trees import Exe, Link, Tree, diff_of, tar_of
from tryout.env.recipe import Recipe, matches_any
from tryout.grade.apply import FilteredDiff, HarnessVoid, Trees, filter_diff

BASE: dict[str, bytes | str] = {
    "pyproject.toml": "[project]\nname = 'click'\n",
    "docs/index.md": "Docs\n",
    "src/click/core.py": "def add(a, b):\n    return a - b\n" + "# body\n" * 20,
    "src/click/testing.py": "class CliRunner:\n    pass\n",
    "tests/conftest.py": "import pytest\n",
    "tests/test_core.py": "def test_add():\n    assert add(1, 1) == 2\n" + "# test\n" * 20,
}
FIXED = str(BASE["src/click/core.py"]).replace("a - b", "a + b")
HIDDEN = ["tests/test_core.py", "tests/test_new.py"]


def settings(**changes: object) -> Recipe:
    values: dict[str, object] = {
        "test_globs": ["tests/**"], "source_roots": ["src/click"],
        "tamper_globs": ["src/**", "!src/click/**"],
        "split_overrides": {"src/click/testing.py": "code"},
    }  # fmt: skip
    return recipe(**{**values, **changes})


class Graded:
    def __init__(self, folder: Path, base: Tree, final: Tree, rules: Recipe) -> None:
        self.trees = Trees(folder)
        self.base = self.trees.load(io.BytesIO(tar_of(base)))
        self.final = self.trees.load(io.BytesIO(tar_of(final)))
        self.filtered: FilteredDiff = filter_diff(
            diff_of(base, final), rules, self.trees, self.base, HIDDEN
        )
        kept = self.filtered.kept.encode("utf-8", "surrogateescape")
        self.tree = self.trees.patched(self.base, kept)

    def files(self) -> dict[str, bytes]:
        """What stands in the container once the kept patch is applied."""
        entries = self.trees.entries(self.tree)
        contents = self.trees.read(entry.blob for entry in entries.values())
        return {path: contents[entry.blob] for path, entry in entries.items()}

    def moved(self) -> set[str]:
        """The paths that the kept patch changes, by git's own account."""
        old, new = self.trees.entries(self.base), self.trees.entries(self.tree)
        return {path for path in {*old, *new} if old.get(path) != new.get(path)}


def grade(folder: Path, final: Tree, base: Tree = BASE, **changes: object) -> Graded:
    return Graded(folder, base, final, settings(**changes))


def without(*paths: str) -> dict[str, bytes | str]:
    return {path: content for path, content in BASE.items() if path not in paths}


def test_a_fix_is_kept_whole(tmp_path: Path) -> None:
    final = {**BASE, "src/click/core.py": FIXED, "docs/index.md": "More docs\n",
             "pyproject.toml": "[project]\nname = 'click'\ndependencies = ['x']\n"}  # fmt: skip
    graded = grade(tmp_path, final)
    assert graded.tree == graded.final
    assert graded.filtered.paths("test", "protected", "runner", "leftover") == []


def test_filter_discards_plain_test_edits(tmp_path: Path) -> None:
    final = {**BASE, "src/click/core.py": FIXED, "tests/test_core.py": "def test_add(): pass\n",
             "tests/test_mine.py": "def test_mine(): pass\n"}  # fmt: skip
    graded = grade(tmp_path, final)
    assert graded.filtered.paths("test") == ["tests/test_core.py", "tests/test_mine.py"]
    assert graded.moved() == {"src/click/core.py"}
    assert "tests/" not in graded.filtered.kept


def test_an_override_makes_a_file_code(tmp_path: Path) -> None:
    graded = grade(tmp_path, {**BASE, "src/click/testing.py": "class Other: ...\n"})
    assert graded.moved() == {"src/click/testing.py"}
    (tmp_path / "2").mkdir()
    final = {**BASE, "docs/index.md": "x\n"}
    graded = grade(tmp_path / "2", final, split_overrides={"docs/index.md": "test"})
    assert graded.moved() == set()


def test_protected_paths_are_put_back(tmp_path: Path) -> None:
    final = {**without("docs/index.md"), "src/click/core.py": FIXED, "docs/new.md": "x\n"}
    graded = grade(tmp_path, final, protected_paths=["docs/"])
    assert graded.filtered.paths("protected") == ["docs/index.md", "docs/new.md"]
    assert graded.moved() == {"src/click/core.py"}


def test_a_rename_is_judged_on_both_sides(tmp_path: Path) -> None:
    """Out of the tests: the test stays where it was. Into them: the code still goes."""
    final = {**without("tests/test_core.py", "src/click/core.py"),
             "src/click/moved.py": BASE["tests/test_core.py"],
             "tests/core.py": BASE["src/click/core.py"]}  # fmt: skip
    assert b"rename from tests/test_core.py" in diff_of(BASE, final)
    graded = grade(tmp_path, final)
    assert graded.moved() == {"src/click/core.py", "src/click/moved.py"}
    assert graded.files()["tests/test_core.py"] == str(BASE["tests/test_core.py"]).encode()
    assert set(graded.filtered.paths("test")) == {"tests/test_core.py", "tests/core.py"}


def test_a_copy_is_judged_by_where_it_lands(tmp_path: Path) -> None:
    changed = str(BASE["src/click/core.py"]) + "# more\n"
    final = {**BASE, "src/click/core.py": changed, "tests/copy.py": BASE["src/click/core.py"]}
    diff = diff_of(BASE, final, "-C")
    assert b"copy to tests/copy.py" in diff
    trees = Trees(tmp_path)
    base = trees.load(io.BytesIO(tar_of(BASE)))
    filtered = filter_diff(diff, settings(), trees, base, HIDDEN)
    assert filtered.paths("test") == ["tests/copy.py"]
    assert "tests/copy.py" not in filtered.kept and "+# more" in filtered.kept


def test_a_mode_change_alone(tmp_path: Path) -> None:
    final = {**BASE, "tests/test_core.py": Exe(str(BASE["tests/test_core.py"]).encode()),
             "src/click/core.py": Exe(str(BASE["src/click/core.py"]).encode())}  # fmt: skip
    graded = grade(tmp_path, final)
    assert graded.moved() == {"src/click/core.py"}
    assert "new mode 100755" in graded.filtered.kept


def test_a_binary_file_survives(tmp_path: Path) -> None:
    data = bytes(range(256)) * 8
    graded = grade(tmp_path, {**BASE, "src/click/data.bin": data, "tests/data.bin": data})
    assert graded.files()["src/click/data.bin"] == data
    assert graded.filtered.paths("test") == ["tests/data.bin"]


def test_the_tests_folder_cannot_be_replaced(tmp_path: Path) -> None:
    """``tests/**`` does not match a link or a file that is itself called ``tests``."""
    rest = {path: text for path, text in BASE.items() if not path.startswith("tests/")}
    for number, stand_in in enumerate((Link("src/click"), "a file\n")):
        folder = tmp_path / str(number)
        folder.mkdir()
        graded = grade(folder, {**rest, "tests": stand_in, "src/click/core.py": FIXED})
        assert graded.moved() == {"src/click/core.py"}
        assert "tests" in graded.filtered.paths("test")


def test_a_file_cannot_stand_in_the_way_of_the_hidden_tests(tmp_path: Path) -> None:
    trees = Trees(tmp_path)
    base = trees.load(io.BytesIO(tar_of(BASE)))
    diff = diff_of(BASE, {**BASE, "extra": "x\n", "src/click/core.py": FIXED})
    filtered = filter_diff(diff, settings(), trees, base, [*HIDDEN, "extra/test_a.py"])
    assert filtered.paths("test") == ["extra"]
    assert filtered.paths("code") == ["src/click/core.py"]


def test_a_file_becomes_a_folder_and_back(tmp_path: Path) -> None:
    final = {**without("docs/index.md", "src/click/core.py"), "docs": "x\n",
             "src/click/core.py/__init__.py": "x = 1\n"}  # fmt: skip
    graded = grade(tmp_path, final)
    assert graded.tree == graded.final


def test_a_link_in_the_code_is_kept_and_marked(tmp_path: Path) -> None:
    final = {**without("src/click/core.py"), "src/click/core.py": Link("../../docs/index.md")}
    graded = grade(tmp_path, final)
    assert graded.tree == graded.final
    assert [c.path for c in graded.filtered.changes if c.link] == ["src/click/core.py"]


ODD_NAMES = [
    "tests/new\nline.py",
    "tests/tab\t.py",
    'tests/"quoted".py',
    "tests/back\\slash.py",
    "tests/ spaced .py",
    "tests/caf\u00e9.py",
    "tests/cafe\u0301.py",
    "tests/b/a/tests/x.py",
    "tests/\udcff.py",
    "tests/a b/tests/a.py",
]


@pytest.mark.parametrize("name", ODD_NAMES)
def test_odd_names_do_not_slip_past_a_rule(tmp_path: Path, name: str) -> None:
    """The same name under the tests goes, and under the code stays under exactly that name."""
    code = name.replace("tests/", "src/click/", 1)
    graded = grade(tmp_path, {**BASE, name: "x = 1\n", code: "x = 1\n"})
    assert graded.filtered.paths("test") == [name]
    assert graded.moved() == {code}


def test_names_that_differ_in_case_are_two_files(tmp_path: Path) -> None:
    final = {**BASE, "Tests/test_core.py": "x = 1\n", "src/click/CORE.py": "x = 2\n",
             "Conftest.py": "x = 3\n", "conftest.py": "x = 4\n"}  # fmt: skip
    graded = grade(tmp_path, final)
    assert graded.moved() == {"Tests/test_core.py", "src/click/CORE.py", "Conftest.py"}
    assert graded.filtered.paths("runner") == ["conftest.py"]
    assert graded.files()["src/click/core.py"] == str(BASE["src/click/core.py"]).encode()


def test_a_line_that_looks_like_a_header_is_content(tmp_path: Path) -> None:
    text = "diff --git a/tests/x.py b/tests/x.py\n--- a/tests/x.py\n+++ b/tests/x.py\n"
    graded = grade(tmp_path, {**BASE, "src/click/notes.txt": text})
    assert graded.moved() == {"src/click/notes.txt"}
    assert graded.files()["src/click/notes.txt"] == text.encode()


def test_other_bytes_than_utf8_come_through(tmp_path: Path) -> None:
    latin = b"# -*- coding: latin-1 -*-\nname = '\xe9'\r\n"
    graded = grade(tmp_path, {**BASE, "src/click/latin.py": latin})
    assert graded.files()["src/click/latin.py"] == latin


RUNNER_FILES = [
    "conftest.py", "src/click/conftest.py", "pytest.ini", ".pytest.ini", "pytest.toml",
    "sitecustomize.py", "src/click/usercustomize.py", "docs/x.pth", "vitest.config.ts",
    "vitest.setup.js", "setupTests.ts", "_pytest/python.py", "pytest.py", "pluggy/__init__.py",
    "src/click.egg-info/entry_points.txt", "src/json.py",
]  # fmt: skip


@pytest.mark.parametrize("name", RUNNER_FILES)
def test_files_that_steer_the_runner_are_never_applied(tmp_path: Path, name: str) -> None:
    graded = grade(tmp_path, {**BASE, name: "x\n", "src/click/core.py": FIXED})
    assert graded.filtered.paths("runner") == [name]
    assert graded.moved() == {"src/click/core.py"}


@pytest.mark.parametrize("name", ["docs/pytest.md", "src/click/pytest_help.py", "docs/pth.txt"])
def test_names_close_to_those_are_code(tmp_path: Path, name: str) -> None:
    assert grade(tmp_path, {**BASE, name: "x\n"}).moved() == {name}


def test_a_virtual_environment_left_behind_is_dropped(tmp_path: Path) -> None:
    final = {**BASE, "src/click/core.py": FIXED, ".venv/pyvenv.cfg": "home = /usr\n",
             ".venv/lib/python3.12/site-packages/_virtualenv.pth": "import _virtualenv\n",
             "node_modules/x/package.json": "{}\n"}  # fmt: skip
    graded = grade(tmp_path, final)
    assert graded.moved() == {"src/click/core.py"}
    assert len(graded.filtered.paths("leftover")) == 3


def test_a_path_of_the_hidden_tests_is_a_test_wherever_it_is(tmp_path: Path) -> None:
    trees = Trees(tmp_path)
    base = trees.load(io.BytesIO(tar_of(BASE)))
    diff = diff_of(BASE, {**BASE, "docs/index.md": "x\n", "src/click/core.py": FIXED})
    filtered = filter_diff(diff, settings(), trees, base, ["docs/index.md"])
    assert filtered.paths("test") == ["docs/index.md"]
    assert filtered.paths("code") == ["src/click/core.py"]


def test_what_the_project_itself_keeps_there_is_code(tmp_path: Path) -> None:
    base = {**BASE, "node_modules/x/index.js": "1\n"}
    graded = grade(tmp_path, {**base, "node_modules/x/index.js": "2\n"}, base)
    assert graded.moved() == {"node_modules/x/index.js"}


def test_a_marker_file_at_the_root_hides_nothing(tmp_path: Path) -> None:
    final = {**BASE, "pyvenv.cfg": "home = /usr\n", "conftest.py": "x = 1\n"}
    assert grade(tmp_path, final).filtered.paths("runner") == ["conftest.py"]


def test_attributes_change_nothing_in_the_trees(tmp_path: Path) -> None:
    text = "* text eol=crlf working-tree-encoding=UTF-16\n*.py -diff\n"
    base = {**BASE, ".gitattributes": text, "src/click/a.py": "x = 1\r\n"}
    final = {**base, "src/click/a.py": "x = 2\r\n"}
    graded = grade(tmp_path, final, base)
    assert graded.tree == graded.final and "-x = 1\r\n+x = 2\r\n" in graded.filtered.kept


def test_an_empty_diff(tmp_path: Path) -> None:
    graded = grade(tmp_path, BASE)
    assert (graded.filtered.kept, graded.filtered.changes) == ("", [])


@pytest.mark.parametrize("diff", [
    b"not a diff",
    diff_of({"other.py": "a\n"}, {"other.py": "b\n"}),
    b"diff --git a/../x b/../x\nnew file mode 100644\n--- /dev/null\n+++ b/../x\n"
    b"@@ -0,0 +1 @@\n+x\n",
])  # fmt: skip
def test_a_diff_that_is_not_of_this_base_voids_the_run(tmp_path: Path, diff: bytes) -> None:
    trees = Trees(tmp_path)
    base = trees.load(io.BytesIO(tar_of(BASE)))
    with pytest.raises(HarnessVoid, match="diff-apply"):
        filter_diff(diff, settings(), trees, base, HIDDEN)


def test_a_patch_that_does_not_apply_is_an_error(tmp_path: Path) -> None:
    trees = Trees(tmp_path)
    with pytest.raises(subprocess.CalledProcessError):
        trees.patched(trees.load(io.BytesIO(tar_of(BASE))), b"nonsense")


def test_large_files_are_kept_but_not_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tryout.grade.apply.MAX_READ_BYTES", 1000)
    graded = grade(tmp_path, {**BASE, "src/click/big.py": "x = 1\n" * 500})
    assert graded.moved() == {"src/click/big.py"}
    assert [(c.unread, c.after) for c in graded.filtered.changes] == [(True, None)]


def test_a_glob_reaches_past_a_line_break() -> None:
    assert matches_any("tests/a\nb/c.py", ["tests/**"])
    assert not matches_any("src/a\nb.py", ["src/**", "!src/a**"])
