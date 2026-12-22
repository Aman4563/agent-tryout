"""Validation without Docker: the runs are played back by a stand-in for the bench."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from tests.unit import factories
from tests.unit.prs import recipe
from tryout import config, store
from tryout.cli import app
from tryout.env import validate
from tryout.env.testrun import TestRun
from tryout.schema import Validation

FIX = "tests.test_core::test_fix"
OLD = "tests.test_core::test_old"
CODE = (
    "diff --git a/src/click/core.py b/src/click/core.py\n--- a/src/click/core.py\n"
    "+++ b/src/click/core.py\n@@ -1 +1,2 @@\n one = 1\n+two = 2 == 2\n"
)
TEST = (
    "diff --git a/tests/test_core.py b/tests/test_core.py\n--- a/tests/test_core.py\n"
    "+++ b/tests/test_core.py\n@@ -1 +1,2 @@\n x\n+y\n"
)


def patch_of(path: str, head: str = "") -> str:
    return (
        f"diff --git a/{path} b/{path}\n{head}--- a/{path}\n+++ b/{path}\n@@ -1 +1,2 @@\n x\n+y\n"
    )


def ran(outcomes: dict[str, str], **changes: Any) -> TestRun:
    failed = any(outcome in ("failed", "error") for outcome in outcomes.values())
    values: dict[str, Any] = {
        "outcomes": outcomes, "exit_code": int(failed), "seconds": 2.0, "collection_error": False,
        "timed_out": False, "output_tail": "", "unusable": None, "left_behind": None,
    }  # fmt: skip
    return TestRun(**{**values, **changes})


def unusable(reason: str, code: int | None = 2, **outcomes: str) -> TestRun:
    return ran(dict(outcomes), exit_code=code, unusable=reason, collection_error=True)


# --- classify -------------------------------------------------------------------------------


def test_classify_table() -> None:
    table = {
        "fix": (["failed", "failed"], ["passed"] * 3, "f2p"),
        "fix_from_error": (["error", "failed"], ["passed"] * 3, "f2p"),
        "old": (["passed", "passed"], ["passed"] * 3, "p2p"),
        "before_differs": (["passed", "failed"], ["passed"] * 3, "flaky"),
        "after_differs": (["passed", "passed"], ["passed", "failed", "passed"], "flaky"),
        "broken_by_fix": (["passed", "passed"], ["failed"] * 3, "flaky"),
        "skipped_before": (["skipped", "skipped"], ["passed"] * 3, "flaky"),
        "not_there_before": ([None, None], ["passed"] * 3, "flaky"),
        "missing_once_after": (["failed", "failed"], ["passed", None, "passed"], "flaky"),
        "always_skipped": (["skipped"] * 2, ["skipped"] * 3, None),
    }

    def run(side: int, index: int) -> dict[str, str]:
        return {k: v[side][index] for k, v in table.items() if v[side][index]}  # type: ignore

    before = [run(0, i) for i in range(2)]
    after = [run(1, i) for i in range(3)]
    f2p, p2p, flaky = validate.classify(before, after)
    got = {
        **dict.fromkeys(f2p, "f2p"),
        **dict.fromkeys(p2p, "p2p"),
        **dict.fromkeys(flaky, "flaky"),
    }
    assert got == {k: v[2] for k, v in table.items() if v[2]}


def test_flaky_f2p_dropped() -> None:
    before = [{"t": "failed"}] * 2
    after = [{"t": "passed"}, {"t": "failed"}, {"t": "passed"}]
    assert validate.classify(before, after) == ([], [], ["t"])


# --- which files are run --------------------------------------------------------------------


def test_only_files_pytest_would_collect_are_run() -> None:
    patch = "".join(
        [
            patch_of("tests/test_b.py"),
            patch_of("tests/typing/typing_a.py"),
            patch_of("tests/conftest.py"),
            patch_of("tests/data.txt"),
            patch_of("tests/a_test.py"),
            patch_of("tests/test_gone.py", "deleted file mode 100644\nindex 1..0\n"),
        ]
    )
    assert validate.test_files(patch, "python") == ["tests/a_test.py", "tests/test_b.py"]


# --- a whole task ---------------------------------------------------------------------------

Play = Callable[[str, list[str], int], TestRun]


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path)
    store.write_task(factories.task(), CODE, TEST)
    return tmp_path


class Bench:
    """Answers each run by its kind: before, after, empty (no fix) or mutant."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.runs: list[tuple[str, list[str]]] = []
        self.recipe = recipe()
        self.play: Play = lambda kind, files, n: (
            ran({FIX: "failed", OLD: "passed"})
            if kind == "before"
            else ran({FIX: "failed" if kind == "mutant" else "passed", OLD: "passed"})
        )
        self.profile = True
        monkeypatch.setattr(validate, "load_recipe", lambda slug: self.recipe)
        monkeypatch.setattr(validate, "image_for", lambda recipe, sha: "sha256:" + "c" * 64)
        monkeypatch.setattr(validate, "fresh_run", self._run)
        monkeypatch.setattr(validate, "_profiles_agree", lambda bench: self.profile)
        monkeypatch.setattr(
            validate, "patched_texts", lambda *a: {"src/click/core.py": "one = 1\ntwo = 2 == 2\n"}
        )

    def _run(self, bench: Any, files: list[str], code: str, timeout_s: int) -> TestRun:
        kind = "before" if not code else "after" if code == CODE else "mutant"
        self.runs.append((kind, files))
        return self.play(kind, files, sum(k == kind for k, _ in self.runs))


@pytest.fixture
def bench(root: Path, monkeypatch: pytest.MonkeyPatch) -> Bench:
    return Bench(monkeypatch)


ID = "click-3012"


def test_a_good_task_is_valid_and_its_files_say_so(bench: Bench) -> None:
    result = validate.validate_task(ID)
    assert (result.status, result.drop_reason) == ("valid", None)
    assert (result.f2p, result.p2p, result.flaky_dropped) == ([FIX], [OLD], [])
    assert result.gold_resolves and not result.empty_resolves and result.profile_ok
    assert result.image_digest == "sha256:" + "c" * 64
    assert result.after_runs == validate.AFTER_RUNS + validate.STEADY_RUNS
    assert result == store.read_validation(ID)
    task = store.read_task(ID)[0]
    assert task.labels.weak_tests is False
    assert (task.interface_names, task.labels.interface_note) == ([], False)
    kinds = [kind for kind, _ in bench.runs]
    # two before and one more for the check without a fix; the last "after" is the check with it
    assert (kinds.count("before"), kinds.count("after")) == (3, result.after_runs + 1)


def test_mutants_that_nothing_notices_make_the_tests_weak(bench: Bench) -> None:
    bench.play = lambda kind, files, n: ran(
        {FIX: "failed" if kind == "before" else "passed", OLD: "passed"}
    )
    validate.validate_task(ID)
    assert store.read_task(ID)[0].labels.weak_tests is True


def test_names_from_the_output_before_the_fix_reach_the_task(bench: Bench) -> None:
    good = bench.play

    def play(kind: str, files: list[str], n: int) -> TestRun:
        if kind != "before":
            return good(kind, files, n)
        text = "E  AttributeError: module 'click' has no attribute 'new_name'"
        return ran({FIX: "failed", OLD: "passed"}, output_tail=text)

    bench.play = play
    validate.validate_task(ID)
    task = store.read_task(ID)[0]
    assert (task.interface_names, task.labels.interface_note) == (["new_name"], True)


@pytest.mark.parametrize(
    ("kind", "answer", "reason"),
    [
        ("before", ran({FIX: "passed", OLD: "passed"}), "no_f2p"),
        ("after", ran({}, unusable="timed_out", timed_out=True, exit_code=None), "suite_too_slow"),
        ("before", ran({}, unusable="timed_out", timed_out=True, exit_code=None), "suite_too_slow"),
        ("after", unusable("exit_code"), "gold_broken"),
        ("after", unusable("no_cases", 1), "gold_broken"),
        ("before", unusable("exit_code", 137), "before_unusable"),
        ("before", unusable("exit_code", 2), "before_unusable"),
        ("before", unusable("no_junit", 1), "before_unusable"),
    ],
)
def test_drops(bench: Bench, kind: str, answer: TestRun, reason: str) -> None:
    good = bench.play
    bench.play = lambda k, files, n: answer if k == kind else good(k, files, n)
    result = validate.validate_task(ID)
    assert (result.status, result.drop_reason) == ("dropped", reason)
    assert store.read_validation(ID) == result


def test_a_late_failure_with_the_fix_takes_the_test_out(bench: Bench) -> None:
    good = bench.play
    last = validate.AFTER_RUNS + validate.STEADY_RUNS
    bench.play = lambda k, files, n: (
        ran({FIX: "passed", OLD: "failed"}) if (k, n) == ("after", last) else good(k, files, n)
    )
    result = validate.validate_task(ID)
    assert (result.status, result.p2p, result.flaky_dropped) == ("valid", [], [OLD])


def test_a_gold_check_that_fails_is_never_valid(bench: Bench) -> None:
    good = bench.play
    last = validate.AFTER_RUNS + validate.STEADY_RUNS + 1
    bench.play = lambda k, files, n: (
        ran({FIX: "passed"}) if (k, n) == ("after", last) else good(k, files, n)
    )
    result = validate.validate_task(ID)
    assert (result.gold_resolves, result.drop_reason) == (False, "gold_not_resolved")


def test_an_empty_patch_that_resolves_is_never_valid(bench: Bench) -> None:
    good = bench.play
    bench.play = lambda k, files, n: (
        ran({FIX: "passed", OLD: "passed"}) if (k, n) == ("before", 3) else good(k, files, n)
    )
    result = validate.validate_task(ID)
    assert (result.empty_resolves, result.drop_reason) == (True, "empty_resolves")


def test_profiles_that_differ_are_never_valid(bench: Bench) -> None:
    bench.profile = False
    assert validate.validate_task(ID).drop_reason == "profile_mismatch"


def test_a_known_unsteady_test_is_left_out_however_its_runs_end(bench: Bench) -> None:
    bench.recipe = recipe(unsteady_tests={"test_old": "Failed in 5 of 269 runs."})
    result = validate.validate_task(ID)
    assert (result.status, result.p2p, result.flaky_dropped) == ("valid", [], [OLD])
    bench.recipe = recipe(unsteady_tests={"test_fix": "Seen to fail."})
    assert validate.validate_task(ID).drop_reason == "no_f2p"


def test_a_known_unsteady_test_covers_every_case_and_nothing_else() -> None:
    known = {"test_a": "x"}
    assert validate.is_unsteady("tests.m::test_a", known)
    assert validate.is_unsteady("tests.m.K::test_a[x::y-1]", known)
    assert not validate.is_unsteady("tests.m::test_ab", known)
    assert not validate.is_unsteady("tests.test_a::test_c[test_a]", known)


DROP = {3012: {"reason": "issue_contains_fix", "detail": "The issue holds the fix."}}


def test_a_person_s_reason_drops_a_task_that_passes_the_rest(bench: Bench) -> None:
    bench.recipe = recipe(dropped_by_review=DROP, hinted_prs={3012: "Names the line."})
    result = validate.validate_task(ID)
    assert (result.status, result.drop_reason) == ("dropped", "issue_contains_fix")
    assert result.drop_detail == "The issue holds the fix."
    assert result.f2p == [FIX] and result.gold_resolves
    assert store.read_task(ID)[0].labels.hint == "Names the line."


# --- tests that ask for more than was told --------------------------------------------------

MORE = "tests.test_core::test_more"


@pytest.fixture
def unfair(bench: Bench, root: Path) -> Bench:
    """The fix also passes a test for something told nowhere; a partial fix is at hand."""

    def play(kind: str, files: list[str], n: int) -> TestRun:
        fixed = kind == "after"
        good, bad = ("passed", "failed") if fixed else ("failed", "failed")
        return ran({FIX: good, MORE: good if fixed else bad, OLD: "passed"})

    bench.play = play
    bench.recipe = recipe(set_aside={3012: {MORE: "Wants a name that is told nowhere."}})
    folder = root / "recipes/partial-fixes"
    folder.mkdir(parents=True)
    (folder / f"{ID}.patch").write_text("half a fix\n")
    return bench


def test_a_test_set_aside_stays_listed_and_does_not_decide(unfair: Bench) -> None:
    result = validate.validate_task(ID)
    assert (result.status, result.partial_resolves) == ("valid", False)
    assert (result.f2p, result.p2p) == ([FIX], [OLD])
    assert [item.model_dump() for item in result.set_aside] == [
        {"test": MORE, "group": "f2p", "reason": "Wants a name that is told nowhere."}
    ]


def test_with_only_such_tests_nothing_is_left_to_check(unfair: Bench) -> None:
    unfair.recipe = recipe(set_aside={3012: {MORE: "Told nowhere.", FIX: "Told nowhere."}})
    result = validate.validate_task(ID)
    assert (result.drop_reason, len(result.set_aside)) == ("tests_beyond_statement", 2)


def test_the_rest_must_turn_down_a_partial_fix(unfair: Bench) -> None:
    good = unfair.play
    unfair.play = lambda kind, files, n: (
        ran({FIX: "passed", MORE: "failed", OLD: "passed"})
        if kind == "mutant"
        else good(kind, files, n)
    )
    result = validate.validate_task(ID)
    assert (result.drop_reason, result.partial_resolves) == ("tests_do_not_pin_fix", True)


def test_no_task_loses_a_test_without_a_partial_fix_to_try(unfair: Bench, root: Path) -> None:
    (root / f"recipes/partial-fixes/{ID}.patch").unlink()
    with pytest.raises(ValueError, match="incomplete fix"):
        validate.validate_task(ID)


def test_a_misspelled_id_is_not_passed_over(unfair: Bench) -> None:
    unfair.recipe = recipe(set_aside={3012: {"tests.test_core::test_mor": "Told nowhere."}})
    with pytest.raises(ValueError, match="test_mor"):
        validate.validate_task(ID)


# --- a file that does not load before the fix -----------------------------------------------

OTHER = "tests.test_other::test_same"


def test_a_file_that_does_not_load_says_nothing_about_the_others(bench: Bench, root: Path) -> None:
    """pytest runs nothing at all when one of its files does not load."""
    store.write_task(factories.task(), CODE, TEST + patch_of("tests/test_other.py"))
    load_error = unusable("exit_code", 2, **{"::tests.test_core": "error"})

    def play(kind: str, files: list[str], n: int) -> TestRun:
        outcomes = {}
        if "tests/test_core.py" in files:
            if kind == "before":
                return load_error
            outcomes = {FIX: "passed", OLD: "passed"}
        if "tests/test_other.py" in files:
            outcomes[OTHER] = "passed"
        return ran(outcomes)

    bench.play = play
    result = validate.validate_task(ID)
    assert result.status == "valid"
    assert (result.f2p, result.p2p) == ([FIX, OLD], [OTHER])
    assert result.not_loading_before == ["tests/test_core.py"]


# --- writing, resuming, freezing ------------------------------------------------------------


def test_validate_refuses_frozen_task(bench: Bench, root: Path) -> None:
    repo = {"slug": "click", "task_ids": [ID], "task_hashes": {ID: "0" * 64}}
    (root / "tasks/frozen.json").write_text(json.dumps({"repos": [repo]}))
    with pytest.raises(store.FrozenTaskError):
        validate.validate_task(ID)
    assert bench.runs == []
    with pytest.raises(store.FrozenTaskError):
        store.write_validation(factories.validation())
    with pytest.raises(store.FrozenTaskError):
        store.update_task(factories.task())


@pytest.mark.parametrize(
    "change",
    [
        {"gold_resolves": False}, {"empty_resolves": True}, {"profile_ok": False}, {"f2p": []},
        {"status": "dropped"},
        {"set_aside": [{"test": "a::b", "group": "f2p", "reason": "Told nowhere."}]},
    ],
)  # fmt: skip
def test_no_file_can_call_a_task_valid_that_failed_a_check(change: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        Validation.model_validate({**factories.validation().model_dump(), **change})


def test_the_command_goes_on_where_it_stopped(bench: Bench) -> None:
    cli = CliRunner()
    first = cli.invoke(app, ["validate", "--repo", "click"])
    assert first.exit_code == 0, first.output
    assert "click-3012 valid" in first.output
    count = len(bench.runs)
    assert cli.invoke(app, ["validate", "--repo", "click"]).exit_code == 0
    assert len(bench.runs) == count, "nothing changed, nothing is run"

    bench.recipe = recipe(dropped_by_review=DROP)
    assert cli.invoke(app, ["validate", "--repo", "click"]).exit_code == 0
    assert len(bench.runs) == count, "a person's reason needs no new run"
    assert store.read_validation(ID).drop_reason == "issue_contains_fix"
    bench.recipe = recipe()
    cli.invoke(app, ["validate", "--repo", "click"])
    assert store.read_validation(ID).status == "valid"

    bench.recipe = recipe(env={"A": "1"})
    cli.invoke(app, ["validate", "--repo", "click"])
    assert len(bench.runs) == 2 * count, "another environment, new runs"
    cli.invoke(app, ["validate", "--repo", "click", "--again"])
    assert len(bench.runs) == 3 * count


def test_the_command_stops_in_time(bench: Bench) -> None:
    result = CliRunner().invoke(app, ["validate", "--repo", "click", "--max-minutes", "0"])
    assert (result.exit_code, bench.runs) == (3, [])
    assert "1 left" in result.output


def test_one_broken_task_does_not_stop_the_others(bench: Bench) -> None:
    store.write_task(factories.task(3013), CODE, TEST)
    good = bench.play
    calls = []

    def play(kind: str, files: list[str], n: int) -> TestRun:
        calls.append(kind)
        if len(calls) == 1:
            raise RuntimeError("docker went away")
        return good(kind, files, n)

    bench.play = play
    result = CliRunner().invoke(app, ["validate", "--repo", "click"])
    assert result.exit_code == 1
    assert "docker went away" in result.output and "click-3013 valid" in result.output
    assert not (store.task_dir(ID) / "validation.json").exists()


def test_summary_counts_and_runs_nothing(bench: Bench) -> None:
    store.write_validation(factories.validation())
    dropped = factories.validation("click-3013").model_dump()
    dropped |= {"status": "dropped", "drop_reason": "no_f2p", "f2p": []}
    store.write_validation(Validation.model_validate(dropped))
    store.write_task(factories.task(3014), CODE, TEST)
    result = CliRunner().invoke(app, ["validate", "--repo", "click", "--summary"])
    assert result.exit_code == 0, result.output
    for line in ("valid 1", "dropped 1", "  no_f2p 1", "not validated 1"):
        assert line in result.output.splitlines()
    assert bench.runs == []


def test_a_dropped_task_may_be_kept_as_its_validation_alone(bench: Bench) -> None:
    dropped = {**factories.validation("click-3013").model_dump(), "status": "dropped"}
    store.write_validation(Validation.model_validate({**dropped, "drop_reason": "no_f2p"}))
    result = CliRunner().invoke(app, ["validate", "--repo", "click"])
    assert (result.exit_code, "click-3013" in result.output) == (0, False)
    summary = CliRunner().invoke(app, ["validate", "--repo", "click", "--summary"]).output
    assert {"valid 1", "dropped 1", "not validated 0"} <= set(summary.splitlines())


def test_each_validated_task_carries_its_credit(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    credit = {"license": "BSD-3-Clause", "copyright": "2014 Pallets", "license_file": "LICENSE.txt"}
    bench.recipe = recipe(credit=credit)
    monkeypatch.setattr(validate, "file_at", lambda *a: "THE LICENSE TEXT\n")
    validate.validate_task(ID)
    notice = (store.task_dir(ID) / "NOTICE").read_text()
    for text in ("pallets/click/pull/3012", "pallets/click/issues/3001", "BSD-3-Clause",
                 "THE LICENSE TEXT"):  # fmt: skip
        assert text in notice
