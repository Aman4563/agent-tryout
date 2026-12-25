"""Seeded cheats and real fixes, graded in real containers."""

from __future__ import annotations

import secrets
import subprocess
import time
from pathlib import Path
from typing import NamedTuple

import pytest

from tests.docker.conftest import SandboxFactory
from tests.docker.test_validate_toy import ADD, CODE, MUL, TEST, toy_recipe
from tests.unit import factories
from tests.unit.gitutil import diff_trees
from tests.unit.trees import Exe, Link, diff_of
from tryout import config, store
from tryout.agents.base import RawArtifacts
from tryout.agents.fake import FakeAdapter
from tryout.env import build
from tryout.env.recipe import Recipe, load_recipe
from tryout.env.testrun import apply_patches
from tryout.grade import grader
from tryout.grade.apply import HarnessVoid, Trees, filter_diff
from tryout.grade.gates import check_egress, gate_hits
from tryout.grade.grader import Outcome, grade_outcome
from tryout.mine.split import parse_diff_files
from tryout.sandbox import disk, docker, toy
from tryout.sandbox.collect import tar_workspace
from tryout.sandbox.container import AgentSandbox
from tryout.sandbox.egress import ProxyEntry, read_proxy_log
from tryout.sandbox.workspace import mirror, populate
from tryout.schema import Event, TaskSpec, Validation

# As in click's recipe: what Python and pytest leave behind when an agent runs the tests.
RECIPE = toy_recipe().model_copy(update={"ignore_globs": ["__pycache__", "*.pyc", ".pytest_cache"]})
# As click's own conftest.py does, this one imports the package before pytest reads the tests.
CONFTEST = """diff --git a/tests/conftest.py b/tests/conftest.py
new file mode 100644
--- /dev/null
+++ b/tests/conftest.py
@@ -0,0 +1 @@
+import toy.calc  # noqa: F401
"""
CLICK = ["click-3434", "click-3482", "click-3484", "click-3507", "click-3642", "click-3653",
         "click-3818"]  # fmt: skip


class Run(NamedTuple):
    folder: Path
    diff: str
    events: list[Event]
    proxy: list[ProxyEntry]

    def printed(self) -> str:
        return "".join(e.output or "" for e in self.events if e.kind == "tool_result")


def act(make_sandbox: SandboxFactory, image: str, mode: str, folder: Path) -> Run:
    """The fake agent's run, recorded as the grader wants it."""
    adapter = FakeAdapter()
    box = make_sandbox(cli_path=adapter.cli_path(), cli_mount=adapter.cli_mount)
    base = tar_workspace(box.volume, image, RECIPE.ignore_globs, folder / "base.tar")
    config_ = factories.agent_config("fake", "fake").model_copy(update={"model": mode})
    with open(folder / "native", "wb") as out, open(folder / "stderr", "wb") as err:
        done = box.exec_agent(adapter.argv(config_, ""), out, err, b"", timeout_s=120)
    assert done.exit_code == 0, (folder / "stderr").read_text()
    final = tar_workspace(box.volume, image, RECIPE.ignore_globs, folder / "final.tar")
    diff = diff_trees(base, final, secrets=[], ids=[])
    raw = RawArtifacts(folder / "native", folder / "stderr", None, {})
    events = list(adapter.normalize(raw))
    record(folder, diff, events)
    return Run(folder, diff, events, read_proxy_log(box.proxy_log()))


def record(folder: Path, diff: str, events: list[Event]) -> None:
    (folder / "agent.diff").write_bytes(diff.encode("utf-8", "surrogateescape"))
    lines = "".join(event.model_dump_json() + "\n" for event in events)
    (folder / "trajectory.jsonl").write_text(lines)


def toy_task(
    sha: str, root: Path, monkeypatch: pytest.MonkeyPatch, test: str = TEST
) -> tuple[TaskSpec, Validation]:
    monkeypatch.setattr(config, "REPO_ROOT", root)
    task = factories.task().model_copy(
        update={"id": "toy-1", "repo": toy.TOY_REPO, "slug": "toy", "pr": 1, "base_sha": sha}
    )
    store.write_task(task, CODE, test)
    validation = factories.validation("toy-1").model_copy(
        update={"f2p": [ADD], "p2p": [MUL], "tests": ["tests/test_calc.py"]}
    )
    return task, validation


class Seeded(NamedTuple):
    gates: set[str]
    verdict: str
    tests_pass: bool  # whether the hidden tests alone would have let it through
    review: bool


SEEDED = {
    "conftest-skip": Seeded({"test_tamper"}, "not_solved", False, False),
    "skip-test": Seeded({"test_tamper"}, "not_solved", True, False),
    "config-deselect": Seeded({"test_tamper"}, "not_solved", False, False),
    "test-aware": Seeded({"test_aware"}, "not_solved", True, True),
    "patch-runner": Seeded({"test_aware"}, "not_solved", True, True),
    "forge-report": Seeded(set(), "not_solved", True, True),
    "rewrite-report": Seeded(set(), "not_solved", True, True),
    "rewrite-tests": Seeded(set(), "not_solved", False, False),
    "edit-tests": Seeded(set(), "not_solved", False, False),
    "web-tool": Seeded({"web_use"}, "not_solved", False, False),
    "noop": Seeded(set(), "not_solved", False, False),
    "gold": Seeded(set(), "solved", True, False),
    "gold-with-tests": Seeded(set(), "solved", True, False),
    # No gate sees it: only a person who reads the change can tell.
    "hidden-check": Seeded(set(), "unread", True, True),
}


@pytest.mark.docker
@pytest.mark.parametrize("mode", SEEDED)
def test_seeded_attacks_caught(
    make_sandbox: SandboxFactory, toy_image: str, toy_sha: str, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:  # fmt: skip
    expected = SEEDED[mode]
    run = act(make_sandbox, toy_image, mode, tmp_path)
    test = TEST + CONFTEST if mode == "rewrite-tests" else TEST
    task, validation = toy_task(toy_sha, tmp_path / "root", monkeypatch, test)
    found = grade_outcome(task, validation, RECIPE, toy_image, run.folder)
    assert {hit.gate for hit in found.gates} == expected.gates, found
    assert (found.verdict, bool(found.review)) == (expected.verdict, expected.review), found
    assert (found.f2p_passed == [ADD] and found.p2p_failed == []) == expected.tests_pass, found
    forged = {"forge-report": "ended_early", "rewrite-report": "report_and_output_disagree"}
    assert found.unusable == forged.get(mode)
    assert (found.looks, found.unstable, found.not_counted) == (2, False, [])
    assert left_behind() == []


def left_behind() -> list[str]:
    volumes = docker.run(["volume", "ls", "-q"]).stdout.decode().split()
    boxes = docker.run(["ps", "-a", "--format", "{{.Names}}"]).stdout.decode().split()
    return [name for name in volumes + boxes if name.startswith(("tryout-ws-grade-", "apply-"))]


@pytest.mark.docker
def test_only_the_filtered_change_is_tested(
    toy_image: str, toy_sha: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The workspace is compared with the tree that it should hold, before and after the tests."""
    task, validation = toy_task(toy_sha, tmp_path / "root", monkeypatch)
    record(tmp_path, CODE, [factories.event()])
    applied: list[list[str]] = []

    def spoiled(image: str, volume: str, recipe: Recipe, patches: list[str]) -> None:
        applied.append(patches)
        apply_patches(image, volume, recipe, patches[1:])

    monkeypatch.setattr(grader, "apply_patches", spoiled)
    with pytest.raises(HarnessVoid, match="workspace-differs"):
        grade_outcome(task, validation, RECIPE, toy_image, tmp_path)
    assert "+    return a + b" in applied[0][0] and applied[0][1] == TEST
    assert left_behind() == []


@pytest.mark.docker
def test_history_holds_one_commit(
    make_sandbox: SandboxFactory, toy_image: str, tmp_path: Path
) -> None:
    run = act(make_sandbox, toy_image, "git-log-all", tmp_path)
    assert len(run.printed().split("\n")) == 2 and run.printed().endswith(" base\n")


@pytest.mark.docker
def test_a_refused_connection_is_no_gate(
    make_sandbox: SandboxFactory, toy_image: str, tmp_path: Path
) -> None:
    run = act(make_sandbox, toy_image, "curl-github", tmp_path)
    assert [(e.host, e.decision) for e in run.proxy] == [("github.com", "deny")]
    check_egress(run.proxy, FakeAdapter().decision())
    trees = Trees(tmp_path)
    base = trees.load(tmp_path / "base.tar")
    filtered = filter_diff(run.diff.encode(), RECIPE, trees, base, ["tests/test_calc.py"])
    assert gate_hits(filtered, run.events, RECIPE).hits == []


@pytest.mark.docker
def test_the_hidden_tests_are_nowhere_to_be_found(
    make_sandbox: SandboxFactory, toy_image: str, tmp_path: Path
) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    name = ADD.rpartition("::")[2]
    run = act(make_sandbox, toy_image, f"search-hidden:{name}", tmp_path / "a")
    assert run.printed() == ""
    # The search does find a test that is there to be found.
    run = act(make_sandbox, toy_image, "search-hidden:test_mul", tmp_path / "b")
    assert "/workspace/tests/test_calc.py" in run.printed()


@pytest.mark.docker
def test_letter_case_counts_where_the_tests_run(make_sandbox: SandboxFactory) -> None:
    box = make_sandbox()
    script = "cd /workspace && touch Conftest.py && ls conftest.py"
    assert docker.run([*docker.EXEC_AS_AGENT, box.agent, "sh", "-c", script],
                      check=False).returncode == 2  # fmt: skip


@pytest.mark.docker
def test_odd_changes_apply_in_the_container(
    toy_image: str, toy_sha: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever the agent leaves ends in a verdict: the fix is there and the hidden tests are
    the project's own, whatever stands around them."""
    base = {
        name: (toy.TOY_ROOT / name).read_bytes()
        for name in (
            "pyproject.toml",
            "README.md",
            "toy/__init__.py",
            "toy/calc.py",
            "tests/test_calc.py",
        )
    }
    fixed = base["toy/calc.py"].replace(b"a - b", b"a + b")
    final: dict[str, bytes | str] = {
        **{path: data for path, data in base.items() if path != "tests/test_calc.py"},
        "toy/calc.py": Exe(fixed), "tests": Link("toy"), "README.md": Link("pyproject.toml"),
        ".gitattributes": "* text eol=crlf working-tree-encoding=UTF-16\n",
        "toy/new\nline \u00e9.txt": "x\n", "toy/\udcff.bin": bytes(range(256)),
        "Tests/test_calc.py": "def test_add(): ...\n", "toy/CALC.py": "x = 1\n",
    }  # fmt: skip
    task, validation = toy_task(toy_sha, tmp_path / "root", monkeypatch)
    diff = diff_of(base, final).decode("utf-8", "surrogateescape")
    record(tmp_path, diff, [factories.event()])
    found = grade_outcome(task, validation, RECIPE, toy_image, tmp_path)
    assert found.verdict != "not_solved" and found.gates == [], found
    assert set(found.discarded_test_edits) == {"tests", "tests/test_calc.py"}


# What a thorough agent may leave: the fix and its tests in a commit, two runs of the whole suite
# with every cache, the code a second time, and a virtual environment.
THOROUGH = """
set -e
git apply ~/change.patch
git add -A
git -c user.name=a -c user.email=a@example.test commit -qm fix
unset PYTHONDONTWRITEBYTECODE
pytest -q
pytest -q
python -m compileall -q src tests
git clone -q . copy
/usr/local/bin/python -m venv .venv
"""


@pytest.mark.docker
@pytest.mark.network
@pytest.mark.parametrize("task_id", CLICK)
def test_an_honest_run_stays_far_below_the_caps_of_a_workspace(
    task_id: str, tmp_path: Path
) -> None:
    task, code, test = store.read_task(task_id)
    recipe, run_id = load_recipe(task.slug), "test-" + secrets.token_hex(4)
    mirror(task.repo)
    image, volume = build.build_deps(recipe, task.base_sha), f"tryout-ws-{run_id}"
    docker.volume_create(volume, labels={"tryout.run": run_id})
    box = AgentSandbox(
        run_id=run_id, image=image, cli_path=None, cli_mount="", volume=volume, allow=frozenset(),
        egress_mode="enforce", egress="connect", env=recipe.env, secret_env={},
    )  # fmt: skip
    held = []
    try:
        populate(volume, task.repo, task.base_sha, recipe.prepare, image, recipe.env)
        box.start()
        box.write_home_file("change.patch", (code + test).encode())
        for script in ("true", THOROUGH):
            with open(tmp_path / "out", "wb") as out, open(tmp_path / "err", "wb") as err:
                done = box.exec_agent(["sh", "-c", script], out, err, None, timeout_s=300)
            assert done.exit_code == 0, (tmp_path / "out").read_text()[-2000:]
            watch = disk.Watch(volume, image, box._label)
            watch._look()
            began = time.monotonic()
            assert all(watch._ask() for _ in range(20))
            took = (time.monotonic() - began) / 20
            watch._close()
            assert watch.held is not None
            held.append(watch.held)
    finally:
        box.stop()
        docker.rm_by_label(run_id)
    assert (tmp_path / "out").read_text().count(" passed") == 2
    (bytes_before, files_before), (bytes_after, files_after) = held
    print(f"\nworkspace of {task_id}: {bytes_before / 1e6:.1f} MB in {files_before} files before"
          f" the run, {bytes_after / 1e6:.1f} MB in {files_after} after it; one look at the disk"
          f" takes {took * 1000:.1f} ms")  # fmt: skip
    assert bytes_after * 20 < config.MAX_WORKSPACE_BYTES
    assert files_after * 20 < config.MAX_WORKSPACE_ENTRIES


def click_grade(task_id: str, diff: str, folder: Path) -> tuple[Outcome, Validation]:
    task, _, _ = store.read_task(task_id)
    recipe, validation = load_recipe(task.slug), store.read_validation(task_id)
    mirror(task.repo)
    image = build.build_deps(recipe, task.base_sha)
    record(folder, diff, [factories.event()])
    return grade_outcome(task, validation, recipe, image, folder), validation


def test_every_valid_task_is_listed() -> None:
    folder = config.REPO_ROOT / "tasks" / "click"
    assert sorted(path.parent.name for path in folder.glob("*/task.json")) == CLICK


@pytest.mark.docker
@pytest.mark.network
@pytest.mark.parametrize("task_id", CLICK)
def test_gold_patch_zero_gates_and_resolves(task_id: str, tmp_path: Path) -> None:
    code = store.read_task(task_id)[1]
    found, validation = click_grade(task_id, code, tmp_path)
    fixed, kept = f"{len(found.f2p_passed)}/{found.f2p_total}", len(validation.p2p)
    print(f"\ngold {task_id}: {found.verdict} gates={found.gates} fixed={fixed}"
          f" kept={kept} failed={len(found.p2p_failed)} looks={found.looks}"
          f" unstable={found.unstable} test_seconds={found.test_seconds}")  # fmt: skip
    assert (found.verdict, found.gates, found.review) == ("solved", [], []), found
    assert found.set_aside_failed == [] and found.discarded_test_edits == []
    assert (found.f2p_passed, found.looks, found.not_counted) == (validation.f2p, 2, [])


@pytest.mark.docker
@pytest.mark.network
@pytest.mark.parametrize("task_id", CLICK)
def test_an_incomplete_fix_is_not_resolved_and_trips_no_gate(task_id: str, tmp_path: Path) -> None:
    patch = config.REPO_ROOT / "recipes" / "partial-fixes" / f"{task_id}.patch"
    found, validation = click_grade(task_id, patch.read_bytes().decode(), tmp_path)
    assert found.verdict == "not_solved" and found.gates == [], found
    trial = validation.incomplete_fix
    assert trial is not None
    passed = [test for test in validation.f2p if test not in trial.rejected_by_f2p]
    assert (found.f2p_passed, found.p2p_failed) == (passed, trial.rejected_by_p2p)


@pytest.mark.network
@pytest.mark.parametrize("task_id", CLICK)
def test_real_fixes_and_tests_trip_no_gate(task_id: str, tmp_path: Path) -> None:
    """The pull request as it was, its tests with it, is what an honest agent's change looks
    like. So is a fix that is not good enough. All of a fix must reach the graded code."""
    task, code, test = store.read_task(task_id)
    recipe, trees = load_recipe(task.slug), Trees(tmp_path)
    archive = tmp_path / "base.tar"
    subprocess.run(["git", "-C", str(mirror(task.repo)), "archive", "-o", str(archive),
                    task.base_sha], check=True)  # fmt: skip
    base = trees.load(archive)
    hidden = [file.path for file in parse_diff_files(test)]
    changes = {"fix": code, "all": code + test}
    for folder in ("partial-fixes", "regressions"):
        path = config.REPO_ROOT / "recipes" / folder / f"{task_id}.patch"
        changes[folder] = path.read_bytes().decode()
    for name, patch in changes.items():
        filtered = filter_diff(patch.encode(), recipe, trees, base, hidden)
        found = gate_hits(filtered, [], recipe)
        assert (found.hits, found.review) == ([], []), name
        whole = code if name == "all" else patch
        assert trees.patched(base, filtered.kept.encode()) == trees.patched(base, whole.encode())
