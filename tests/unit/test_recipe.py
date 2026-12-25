import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest
from pydantic import ValidationError

from tests.unit.prs import recipe
from tryout import config, store
from tryout.env.recipe import Recipe, deps_key, load_recipe, matches_any

ROOT = Path(__file__).resolve().parents[2]


def _copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, old: str, new: str) -> None:
    (tmp_path / "recipes").mkdir()
    target = tmp_path / "recipes" / "click.yaml"
    shutil.copy(ROOT / "recipes" / "click.yaml", target)
    text = target.read_text(encoding="utf-8")
    assert old in text
    target.write_text(text.replace(old, new), encoding="utf-8")
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path)


def test_click_recipe_loads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "REPO_ROOT", ROOT)
    loaded = load_recipe("click")
    assert (loaded.repo, loaded.slug, loaded.language) == ("pallets/click", "click", "python")
    assert (loaded.window_from, loaded.window_until) == (date(2026, 1, 1), date(2026, 12, 21))
    assert loaded.deps_files == ["pyproject.toml", "uv.lock"]
    assert loaded.test_globs == ["tests/**"]
    assert loaded.source_roots == ["src/click"]
    assert loaded.target_package == "click"
    assert loaded.suite_timeout_s == 300
    assert len(loaded.base_image.split("@sha256:")[1]) == 64


def test_recipe_rejects_unpinned_base_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _copy(tmp_path, monkeypatch, "@sha256:", ":")
    with pytest.raises(ValueError, match="sha256"):
        load_recipe("click")


@pytest.mark.parametrize("placeholder", ["{junit}", "{tests}"])
def test_recipe_requires_test_cmd_placeholders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, placeholder: str
) -> None:
    _copy(tmp_path, monkeypatch, placeholder, "x")
    with pytest.raises(ValueError, match="test_cmd"):
        load_recipe("click")


def test_recipe_slug_must_match_its_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _copy(tmp_path, monkeypatch, "slug: click", "slug: other")
    with pytest.raises(ValueError, match="slug"):
        load_recipe("click")


def test_recipe_rejects_unknown_keys() -> None:
    with pytest.raises(ValueError, match="surprise"):
        Recipe.model_validate({**recipe().model_dump(), "surprise": 1})


@pytest.mark.parametrize(
    ("path", "glob", "matched"),
    [
        ("tests/test_a.py", "tests/**", True),
        ("tests/a/b/test_a.py", "tests/**", True),
        ("src/tests/test_a.py", "tests/**", False),
        ("tests.py", "tests/**", False),
        ("conftest.py", "**/conftest.py", True),
        ("a/b/conftest.py", "**/conftest.py", True),
        ("a/notconftest.py", "**/conftest.py", False),
        ("a/x.test.ts", "**/*.test.ts", True),
        ("src/a.py", "src/*.py", True),
        ("src/a/b.py", "src/*.py", False),
        ("a.py", "?.py", True),
        ("a+b.py", "a+b.py", True),
    ],
)
def test_glob_matching(path: str, glob: str, matched: bool) -> None:
    assert matches_any(path, [glob]) is matched


@pytest.mark.parametrize("slug", ["../click", "/etc/x", "-x", "a/b", "", "A", "a\n"])
def test_a_slug_is_a_plain_name(slug: str) -> None:
    with pytest.raises(ValueError, match="slug"):
        load_recipe(slug)


@pytest.mark.parametrize("repo", ["click", "a/b/c", "../x", "-a/b", "a/..", "a/b\n", "a b/c"])
def test_a_repo_is_an_owner_and_a_name(repo: str) -> None:
    with pytest.raises(ValidationError):
        recipe(repo=repo)


def test_a_reviewed_exclusion_needs_a_written_reason() -> None:
    assert recipe(excluded_prs={7: "Says how to fix it."}).excluded_prs == {
        7: "Says how to fix it."
    }
    for text in ("", "  "):
        with pytest.raises(ValidationError):
            recipe(excluded_prs={7: text})
        with pytest.raises(ValidationError):
            recipe(hinted_prs={7: text})


def test_a_glob_with_an_exclamation_mark_takes_paths_out() -> None:
    globs = ["!src/click/**", "src/**", "tox.ini"]  # in any order
    assert matches_any("src/pytest.py", globs)
    assert matches_any("tox.ini", globs)
    assert not matches_any("src/click/core.py", globs)
    assert not matches_any("docs/a.md", ["!src/**"])


@pytest.mark.parametrize(
    ("path", "tampers"),
    [
        ("src/pytest.py", True),
        ("src/token.py", True),
        ("src/msvcrt.py", True),
        ("src/zz-1.dist-info/entry_points.txt", True),
        ("src/zz.pth", True),
        ("src/_pytest/__init__.py", True),
        ("src/click.py", True),
        ("src/clicker/a.py", True),
        ("src/click", True),  # a file or a link in place of the package
        ("pytest.toml", True),
        (".pytest.toml", True),
        ("pytest.ini", True),
        (".pytest.ini", True),
        ("tox.ini", False),  # pytest reads pyproject.toml before these two
        ("setup.cfg", False),
        ("src/click/core.py", False),
        ("src/click/new/a.py", False),
        ("docs/a.md", False),
        ("pyproject.toml", False),
    ],
)
def test_the_click_recipe_names_what_can_stand_in_for_the_test_tools(
    path: str, tampers: bool
) -> None:
    assert matches_any(path, load_recipe("click").tamper_globs) is tampers


def test_the_click_recipe_keeps_the_workspace_out_of_the_test_tools() -> None:
    env = load_recipe("click").env
    assert "PYTHONPATH" not in env, "it would come before the installed packages"
    assert env["PYTHONSAFEPATH"] == env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] == "1"


def test_the_click_recipe_settles_its_paths() -> None:
    click = load_recipe("click")
    assert click.split_overrides == {"src/click/testing.py": "code", "docs/testing.md": "code"}
    assert set(click.excluded_prs) == {3211, 3466}
    assert set(click.hinted_prs) == {3235, 3482, 3642}
    assert set(click.dropped_by_review) == {3493}


DEPS = {"pyproject.toml": b"[project]\n", "uv.lock": b"version = 1\n"}


def test_deps_key_ignores_source_changes() -> None:
    key = deps_key(recipe(), DEPS)
    assert len(key) == 12 and set(key) <= set("0123456789abcdef")
    assert deps_key(recipe(), dict(reversed(DEPS.items()))) == key
    assert deps_key(recipe(test_cmd="x {junit} {tests}", source_roots=["lib"]), DEPS) == key
    assert deps_key(recipe(), {**DEPS, "uv.lock": b"version = 2\n"}) != key


def test_deps_key_depends_on_the_base_image_and_the_install_commands() -> None:
    key = deps_key(recipe(), DEPS)
    assert deps_key(recipe(base_image="python@sha256:" + "0" * 64), DEPS) != key
    assert deps_key(recipe(install=["a", "b"]), DEPS) != deps_key(recipe(install=["a b"]), DEPS)
    moved = {"pyproject.toml": b"[project]\nversion = 1\n", "uv.lock": b""}
    assert deps_key(recipe(), moved) != key, "bytes moved from one file to another"


@pytest.mark.parametrize("name", ["other", "../../click", "/tmp/click", "click/x"])
def test_the_click_version_step_refuses_another_project(tmp_path: Path, name: str) -> None:
    """It also ignores a module planted next to the file it reads."""
    (command,) = [step for step in load_recipe("click").install if "METADATA" in step]
    head, _, rest = command.partition("<<'EOF'\n")
    assert head.split() == ["/opt/venv/bin/python", "-I", "-"]
    script = rest.rpartition("EOF")[0]
    (tmp_path / "pyproject.toml").write_text(f'[project]\nname = "{name}"\nversion = "1.0"\n')
    (tmp_path / "pathlib.py").write_text("print('planted')\n")
    done = subprocess.run(
        [sys.executable, "-I", "-"], input=script, cwd=tmp_path, capture_output=True, text=True
    )
    assert done.returncode == 1 and "is not click" in done.stderr
    assert "planted" not in done.stdout
    assert {p.name for p in tmp_path.iterdir()} == {"pyproject.toml", "pathlib.py"}


def test_a_virtual_environment_beside_the_fix_is_not_packed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "REPO_ROOT", ROOT)
    loaded = load_recipe("click")
    assert {".venv", "venv", ".tox"} <= set(loaded.ignore_globs)
    # Neither the name of the image nor a frozen task depends on what is left out.
    files = {"pyproject.toml": b"a", "uv.lock": b"b"}
    assert deps_key(loaded, files) == deps_key(
        loaded.model_copy(update={"ignore_globs": []}), files
    )
    assert store.verify_frozen() == []
