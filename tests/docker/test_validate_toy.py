"""The whole validation on the toy repository, in real containers."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.unit import factories
from tests.unit.prs import recipe
from tryout import config, store
from tryout.env import validate
from tryout.sandbox import docker, toy

HIDDEN = toy.TOY_ROOT / "hidden"
CODE = (HIDDEN / "code.patch").read_text()
TEST = (HIDDEN / "test.patch").read_text()
ADD, MUL = "tests.test_calc::test_add", "tests.test_calc::test_mul"

pytestmark = pytest.mark.docker


@pytest.fixture
def toy_task(toy_image: str, toy_sha: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    settings = recipe(
        repo=toy.TOY_REPO, slug="toy", source_roots=["toy"], target_package="toy",
        env={"PYTHONDONTWRITEBYTECODE": "1"},
        test_cmd="python -m pytest -p no:cacheprovider --junitxml={junit} {tests}",
    )  # fmt: skip
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path / "root")
    monkeypatch.setattr(validate, "load_recipe", lambda slug: settings)
    monkeypatch.setattr(validate, "image_for", lambda recipe, sha: toy_digest(toy_image))
    # The later runs repeat the first ones; the number is for real tasks.
    monkeypatch.setattr(validate, "STEADY_RUNS", 1)
    task = factories.task().model_copy(
        update={"id": "toy-1", "repo": toy.TOY_REPO, "slug": "toy", "pr": 1, "base_sha": toy_sha}
    )
    store.write_task(task, CODE, TEST)
    return "toy-1"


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
    result = validate.validate_task(toy_task)
    assert result.f2p == ["tests.test_extra::test_extra"]
    assert result.p2p == [ADD, MUL]
    assert result.not_loading_before == ["tests/test_extra.py"]
    assert result.status == "valid"
