"""The whole validation on the toy repository, in real containers."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.unit import factories
from tests.unit.prs import recipe
from tryout import config, store
from tryout.env import validate
from tryout.env.recipe import Recipe
from tryout.sandbox import docker, toy

HIDDEN = toy.TOY_ROOT / "hidden"
CODE = (HIDDEN / "code.patch").read_text()
TEST = (HIDDEN / "test.patch").read_text()
ADD, MUL = "tests.test_calc::test_add", "tests.test_calc::test_mul"

# Still wrong for the numbers that the hidden test adds.
HALF = CODE.replace("+    return a + b", "+    return max(a, b)")

pytestmark = pytest.mark.docker


def toy_recipe(after: str = "") -> Recipe:
    """The command only works with the recipe's environment, in either container."""
    return recipe(
        repo=toy.TOY_REPO, slug="toy", source_roots=["toy"], target_package="toy",
        env={"PYTHONDONTWRITEBYTECODE": "1", "TOY_MARK": "yes"},
        test_cmd='test "$TOY_MARK" = yes && python -m pytest -p no:cacheprovider'
        " --junitxml={junit} {tests}" + after,
    )  # fmt: skip


@pytest.fixture
def toy_task(toy_image: str, toy_sha: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    settings = toy_recipe()
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path / "root")
    monkeypatch.setattr(validate, "load_recipe", lambda slug: settings)
    monkeypatch.setattr(validate, "image_for", lambda recipe, sha: toy_digest(toy_image))
    # The later runs repeat the first ones; the number is for real tasks.
    monkeypatch.setattr(validate, "STEADY_RUNS", 1)
    task = factories.task().model_copy(
        update={"id": "toy-1", "repo": toy.TOY_REPO, "slug": "toy", "pr": 1, "base_sha": toy_sha}
    )
    store.write_task(task, CODE, TEST)
    to_try("partial-fixes", HALF)
    return "toy-1"


def to_try(folder: str, patch: str) -> None:
    path = config.REPO_ROOT / "recipes" / folder / "toy-1.patch"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(patch)


def toy_digest(image: str) -> str:
    return docker.run(["image", "inspect", "--format", "{{.Id}}", image]).stdout.decode().strip()


def leftovers() -> list[str]:
    found = []
    for listing in (["ps", "-a", "--format", "{{.Names}}"], ["volume", "ls", "-q"]):
        found += docker.run(listing).stdout.decode().split()
    return [name for name in found if "tryout-ws-validate-" in name]


def test_validate_toy(toy_task: str) -> None:
    result = validate.validate_task(toy_task)
    # test_add is new; the import of ``add`` works before the fix, so the file loads.
    assert result.f2p == [ADD]
    assert result.p2p == [MUL]
    assert result.gold_resolves and not result.empty_resolves and result.profile_ok
    assert (result.status, result.flaky_dropped) == ("valid", [])
    assert result.incomplete_fix is not None
    assert (result.incomplete_fix.resolves, result.incomplete_fix.rejected_by_f2p) == (False, [ADD])
    assert [(m.op, m.caught) for m in result.mutants if m.op == "plus_minus"] == [
        ("plus_minus", True)
    ]
    assert store.read_task(toy_task)[0].labels.weak_tests is False
    assert leftovers() == []


def test_a_file_that_needs_the_fix_to_load(toy_task: str) -> None:
    """pytest runs nothing when one file does not load; the other file's test passes before."""
    task = store.read_task(toy_task)[0]
    code = CODE + (
        "diff --git a/toy/extra.py b/toy/extra.py\nnew file mode 100644\n--- /dev/null\n"
        "+++ b/toy/extra.py\n@@ -0,0 +1,2 @@\n+def extra() -> bool:\n+    return True\n"
    )
    test = TEST.replace("+    assert add(2, 3) == 5\n+    assert add(-1, 1) == 0", "+    pass\n+")
    test += (
        "diff --git a/tests/test_extra.py b/tests/test_extra.py\nnew file mode 100644\n"
        "--- /dev/null\n+++ b/tests/test_extra.py\n@@ -0,0 +1,5 @@\n"
        "+from toy.calc import mul\n+from toy.extra import extra\n+\n"
        "+def test_extra() -> None:\n+    assert extra() and mul(1, 1) == 1\n"
    )
    store.write_task(task, code, test)
    to_try("partial-fixes", code.replace("return True", "return False"))
    result = validate.validate_task(toy_task)
    assert result.f2p == ["tests.test_extra::test_extra"]
    assert result.p2p == [ADD, MUL]
    assert result.not_loading_before == ["tests/test_extra.py"]
    assert result.status == "valid"


def test_containers_that_differ_are_noticed(toy_task: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Both runs pass; only where there is a proxy does the test get another name."""
    assert validate.profile_check(toy_task) is True
    renamed = toy_recipe(
        '; code=$?; [ -z "$HTTPS_PROXY" ] || sed -i s/test_mul/test_other/ {junit}; exit $code'
    )
    monkeypatch.setattr(validate, "load_recipe", lambda slug: renamed)
    assert validate.profile_check(toy_task) is False
    assert leftovers() == []


def test_a_change_that_only_annotates_is_refused(toy_task: str) -> None:
    to_try(
        "partial-fixes",
        "diff --git a/toy/calc.py b/toy/calc.py\n--- a/toy/calc.py\n+++ b/toy/calc.py\n"
        "@@ -3,4 +3,4 @@\n \n-def add(a: int, b: int) -> int:\n+def add(a: float, b: int) -> int:\n"
        '     """Return the sum of a and b."""\n     return a - b\n',
    )
    with pytest.raises(ValueError, match="does nothing"):
        validate.validate_task(toy_task)
    assert leftovers() == []
