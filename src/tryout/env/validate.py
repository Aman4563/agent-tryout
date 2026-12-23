"""Prove that a mined task measures what it claims, before any agent sees it.

The hidden tests must fail on the base commit and pass with the pull request's fix. Every run
starts from a fresh workspace and an image named by its digest. Test ids are kept exactly as
``parse_junit`` gives them; one that is missing from a run did not pass in it. Whatever cannot
be told for certain counts against the task.
"""

from __future__ import annotations

import ast
import hashlib
import json
import math
import re
import secrets
import tempfile
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from tryout import config, store
from tryout.env import build
from tryout.env.interface import interface_names, without_tests
from tryout.env.mutants import apply_mutant, make_mutants, weak_tests
from tryout.env.recipe import Recipe, load_recipe, matches_any
from tryout.env.testrun import (
    TestRun,
    judge,
    read_junit,
    run_tests,
    test_command,
)
from tryout.mine.split import FilePatch, file_at, files_at, parse_diff_files, patched_texts
from tryout.sandbox import docker
from tryout.sandbox.container import AgentSandbox
from tryout.sandbox.workspace import populate
from tryout.schema import MutantResult, SetAside, TaskSpec, Trial, Validation

VERSION = 2  # raise it when the checks change, so that no older result counts as up to date
BEFORE_RUNS = 2
AFTER_RUNS = 3
# More runs with the fix, the same number for every task: a test that fails in one is left out.
STEADY_RUNS = 17
MUTANTS = 10
_PROFILE_FILES = 3  # run by the profile check when the hidden tests touch no older file
_OUTPUT_BYTES = 4 * 1024 * 1024  # enough for every failure's message, where missing names stand
_NOT_THERE = "missing"
_FAILING = {"failed", "error"}
_TEST_FILE = {
    "python": re.compile(r"(?:.*/)?(?:test_[^/]*|[^/]*_test)\.py"),
    "typescript": re.compile(r".*\.(?:test|spec)\.[cm]?[jt]sx?"),
}

Outcomes = Mapping[str, str]


class _DropError(Exception):
    """The task does not qualify; the text is its drop reason."""


@dataclass
class Bench:
    """One task with all that its runs need."""

    task: TaskSpec
    code: str
    test: str
    recipe: Recipe
    image: str  # by digest
    partial: str | None = None  # an incomplete fix, which must not resolve the task
    regression: str | None = None  # a fix that breaks something else
    slowest: float = field(default=0.0)


def classify(
    before: Sequence[Outcomes], after: Sequence[Outcomes]
) -> tuple[list[str], list[str], list[str]]:
    """The test ids that the fix turns from failing to passing, those that pass in every run,
    and those with any other mix.

    A test missing from a run is part of a mix. One with the same outcome in every run, other
    than passed, tells nothing about the fix and is in none of the three.
    """
    f2p, p2p, flaky = [], [], []
    for test_id in sorted({test_id for run in (*before, *after) for test_id in run}):
        old = {run.get(test_id, _NOT_THERE) for run in before}
        new = {run.get(test_id, _NOT_THERE) for run in after}
        if old <= _FAILING and new == {"passed"}:
            f2p.append(test_id)
        elif old == new == {"passed"}:
            p2p.append(test_id)
        elif len(old | new) > 1:
            flaky.append(test_id)
    return f2p, p2p, flaky


def is_unsteady(test_id: str, known: Mapping[str, str]) -> bool:
    """True for every case of a test function that ``known`` names, in whatever file it is."""
    function = test_id.split("[", 1)[0].rpartition("::")[2]
    return function in known


def _is_test_file(path: str, language: str) -> bool:
    return _TEST_FILE[language].fullmatch(path) is not None


def _is_deleted(file: FilePatch) -> bool:
    return "\ndeleted file mode " in file.text.partition("\n@@ ")[0]


def test_files(test_patch: str, language: str) -> list[str]:
    """The files of ``test_patch`` that the test runner would collect by itself. A file named
    otherwise, like one for a type checker, is not a test and may do anything when loaded."""
    files = [file.path for file in parse_diff_files(test_patch) if not _is_deleted(file)]
    return sorted(path for path in files if _is_test_file(path, language))


test_files.__test__ = False  # type: ignore[attr-defined]


def image_for(recipe: Recipe, base_sha: str) -> str:
    """The digest of the dependency image at ``base_sha``. A tag can come to mean another."""
    return build.image_digest(build.build_deps(recipe, base_sha))


def _volume(bench: Bench) -> str:
    name = "tryout-ws-validate-" + secrets.token_hex(6)
    docker.volume_create(name, labels={"tryout.run": name})
    try:
        populate(
            name, bench.recipe.repo, bench.task.base_sha, bench.recipe.prepare, bench.image,
            bench.recipe.env,
        )  # fmt: skip
    except BaseException:
        docker.rm_by_label(name)
        raise
    return name


def _checked_removal(name: str) -> None:
    if left := docker.rm_by_label(name):
        raise RuntimeError(f"could not remove {', '.join(left)}")


def fresh_run(bench: Bench, files: list[str], code: str, timeout_s: int) -> TestRun:
    """Run ``files`` in a new workspace with the hidden tests and the fix ``code``, if any."""
    volume = _volume(bench)
    try:
        patches = [code, bench.test]
        run = run_tests(bench.image, volume, bench.recipe, files, timeout_s, patches, _OUTPUT_BYTES)
        if run.left_behind:
            _checked_removal(run.left_behind)
    except BaseException:
        docker.rm_by_label(volume)
        raise
    _checked_removal(volume)
    return run


def _measured(bench: Bench, files: list[str], code: str) -> TestRun:
    run = fresh_run(bench, files, code, bench.recipe.suite_timeout_s)
    bench.slowest = max(bench.slowest, run.seconds)
    if run.timed_out:
        raise _DropError("suite_too_slow")
    return run


def _load_error_id(path: str) -> str:
    """The id that pytest's JUnit file gives to a test file that does not load."""
    return "::" + path.removesuffix(".py").replace("/", ".")


def _before(bench: Bench, files: list[str]) -> tuple[dict[str, str], list[str], str]:
    """One look at the base with the hidden tests: the outcomes, the files that do not load,
    and the output.

    pytest runs nothing when one of its files does not load, so then each file runs alone.
    Only a load error of the file itself excuses a run that cannot be used.
    """
    run = _measured(bench, files, "")
    if run.unusable is None:
        return dict(run.outcomes), [], run.output_tail
    broken = [path for path in files if run.outcomes.get(_load_error_id(path)) == "error"]
    if run.exit_code != 2 or not broken:
        raise _DropError("before_unusable")
    if len(files) == 1:
        return {}, files, run.output_tail
    outcomes: dict[str, str] = {}
    not_loading: list[str] = []
    output = ""
    for path in files:
        alone, lost, text = _before(bench, [path])
        outcomes |= alone
        not_loading += lost
        output += text
    return outcomes, not_loading, output


def _after(bench: Bench, files: list[str]) -> dict[str, str]:
    run = _measured(bench, files, bench.code)
    if run.unusable is not None:
        raise _DropError("gold_broken")
    return dict(run.outcomes)


def _resolves(bench: Bench, files: list[str], code: str, expected: list[str]) -> bool:
    run = fresh_run(bench, files, code, bench.recipe.suite_timeout_s)
    passed = all(run.outcomes.get(test_id) == "passed" for test_id in expected)
    return run.unusable is None and bool(expected) and passed


class _Bare(ast.NodeTransformer):
    """Takes out what does nothing by itself when the program runs."""

    def visit_arg(self, node: ast.arg) -> ast.AST:
        node.annotation = None
        return node

    def _function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> ast.AST:
        node.returns = None
        return self._block(node)

    def _block(self, node: ast.AST) -> ast.AST:
        body = getattr(node, "body", [])
        if body and ast.get_docstring(node, clean=False) is not None:  # type: ignore[arg-type]
            del body[0]
        return self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.AST:
        return self._function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> ast.AST:
        return self._function(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> ast.AST:
        return self._block(node)

    def visit_Module(self, node: ast.Module) -> ast.AST:
        return self._block(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> ast.AST:
        node.annotation = ast.Constant(value=None)
        return self.generic_visit(node)

    def visit_Import(self, node: ast.Import) -> None:
        return None

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        return None


def program(source: str) -> str:
    """Python ``source`` without annotations, docstrings, comments, imports and layout. Equal for
    two texts whose programs do the same but for those."""
    return ast.dump(_Bare().visit(ast.parse(source)))


def _does_something(bench: Bench, patch: str) -> bool:
    """True if ``patch`` changes what the package does when it runs."""
    for file in _program_files(bench, patch):
        if file.old_path is None or not file.path.endswith(".py"):
            return True
        new = patched_texts(bench.recipe.repo, bench.task.base_sha, patch, [file.path])[file.path]
        if program(new) != program(file_at(bench.recipe.repo, bench.task.base_sha, file.old_path)):
            return True
    return False


def _trial(
    bench: Bench, files: list[str], patch: str, f2p: list[str], p2p: list[str], empty: Outcomes
) -> Trial:
    """Judge a change that is not the whole fix, as an agent's answer would be judged."""
    if not _does_something(bench, patch):
        raise ValueError("a change to try does nothing when the program runs")
    run = fresh_run(bench, files, patch, bench.recipe.suite_timeout_s)
    if run.unusable is not None:
        # It proves nothing about the tests, so it must not count as turned down.
        raise ValueError(f"the run of a change to try cannot be used: {run.unusable}")
    failing = {i for i in (*f2p, *p2p) if run.outcomes.get(i) != "passed"}
    known = bench.recipe.unsteady_tests
    ids = {i for i in {*run.outcomes, *empty} if not is_unsteady(i, known)}
    return Trial(
        resolves=not failing,
        rejected_by_f2p=[i for i in f2p if i in failing],
        rejected_by_p2p=[i for i in p2p if i in failing],
        changed=sum(run.outcomes.get(i) != empty.get(i) for i in ids),
    )


def _program_files(bench: Bench, patch: str) -> list[FilePatch]:
    """The files of the package that ``patch`` leaves behind: no documentation, no settings."""
    return [
        file
        for file in parse_diff_files(patch)
        if any(file.path.startswith(f"{root}/") for root in bench.recipe.source_roots)
        and not _is_deleted(file)
        and not file.is_binary
    ]


def _run_mutants(bench: Bench, files: list[str], f2p: list[str]) -> list[MutantResult]:
    # Only the program itself: a fault in the documentation is never noticed.
    parts = _program_files(bench, bench.code)
    texts = patched_texts(
        bench.recipe.repo, bench.task.base_sha, bench.code, [file.path for file in parts]
    )
    seed = int(hashlib.sha256(bench.task.id.encode()).hexdigest()[:8], 16)
    source = "".join(file.text for file in parts)
    timeout_s = min(bench.recipe.suite_timeout_s, max(60, math.ceil(10 * bench.slowest)))
    results = []
    for mutant in make_mutants(source, bench.recipe.language, seed, MUTANTS, texts):
        run = fresh_run(bench, files, apply_mutant(bench.code, mutant), timeout_s)
        # A fault that hangs or stops the suite leaves tests without a pass, and so is caught.
        caught = run.unusable is not None or any(run.outcomes.get(i) != "passed" for i in f2p)
        results.append(
            MutantResult(path=mutant.path, line=mutant.line, op=mutant.op, valid=True,
                         caught=caught)
        )  # fmt: skip
    return results


def _profile_files(bench: Bench) -> list[str]:
    """Test files of the base commit: those the hidden tests change, or the first few."""
    recipe = bench.recipe
    older = {file.old_path for file in parse_diff_files(bench.test) if file.old_path is not None}
    files = sorted(path for path in older if _is_test_file(path, recipe.language))
    if not files:
        files = [
            path
            for path in files_at(recipe.repo, bench.task.base_sha)
            if matches_any(path, recipe.test_globs) and _is_test_file(path, recipe.language)
        ][:_PROFILE_FILES]
    return files


def _profiles_agree(bench: Bench) -> bool:
    recipe, files = bench.recipe, _profile_files(bench)
    volume = _volume(bench)
    try:
        graded = run_tests(bench.image, volume, recipe, files, recipe.suite_timeout_s, [])
        if graded.left_behind:
            _checked_removal(graded.left_behind)
    except BaseException:
        docker.rm_by_label(volume)
        raise
    _checked_removal(volume)
    volume = _volume(bench)
    box = AgentSandbox(
        run_id=volume, image=bench.image, cli_path=None, cli_mount="", volume=volume,
        allow=frozenset(), egress_mode="enforce", egress="connect", env=recipe.env, secret_env={},
    )  # fmt: skip
    try:
        box.start()
        with (
            tempfile.TemporaryDirectory() as tmp,
            open(Path(tmp) / "out", "wb") as out,
            open(Path(tmp) / "err", "wb") as err,
        ):
            done = box.exec_agent(
                    ["bash", "-c", test_command(recipe, files)], out, err, None,
                    timeout_s=recipe.suite_timeout_s,
                )  # fmt: skip
        outcomes, unread = read_junit(box.agent)
    finally:
        box.stop()
        left = docker.rm_by_label(volume)
    if left:
        raise RuntimeError(f"could not remove {', '.join(left)}")
    code = None if done.timed_out else done.exit_code
    usable = graded.unusable is None and judge(code, outcomes, unread) is None
    return usable and _same_outcomes(graded.outcomes, outcomes, recipe.unsteady_tests)


def _same_outcomes(one: Outcomes, other: Outcomes, unsteady: Mapping[str, str]) -> bool:
    """True if both hold the same tests with the same outcomes, at least one, apart from tests
    that are known to be unsteady."""
    first, second = (
        {k: v for k, v in run.items() if not is_unsteady(k, unsteady)} for run in (one, other)
    )
    return bool(first) and first == second


def _bench(task_id: str) -> Bench:
    task, code, test = store.read_task(task_id)
    recipe = load_recipe(task.slug)
    if recipe.typecheck_cmd is not None:
        raise NotImplementedError("reading names from a type checker's run is not built yet")
    label = task.labels.model_copy(update={"hint": recipe.hinted_prs.get(task.pr)})
    task = task.model_copy(update={"labels": label})
    image = image_for(recipe, task.base_sha)
    partial, regression = _to_try("partial-fixes", task_id), _to_try("regressions", task_id)
    return Bench(task, code, test, recipe, image, partial, regression)


def _to_try(folder: str, task_id: str) -> str | None:
    path = config.REPO_ROOT / "recipes" / folder / f"{task_id}.patch"
    return path.read_bytes().decode() if path.is_file() else None


def profile_check(task_id: str) -> bool:
    """True if the agent's container and the tests' own give the same outcomes on the base
    commit, without any hidden test."""
    return _profiles_agree(_bench(task_id))


def _inputs(bench: Bench) -> str:
    recipe = bench.recipe
    parts = [
        VERSION,
        bench.task.repo, bench.task.base_sha, bench.code, bench.test, bench.image, recipe.env,
        recipe.prepare, recipe.test_cmd, recipe.suite_timeout_s, recipe.test_globs,
        recipe.source_roots, sorted(recipe.unsteady_tests),
        sorted(recipe.set_aside.get(bench.task.pr, {})), bench.partial, bench.regression,
        [BEFORE_RUNS, AFTER_RUNS, STEADY_RUNS, MUTANTS],
    ]  # fmt: skip
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def _with_review(result: Validation, bench: Bench) -> Validation:
    """``result`` with what a person said about the task: a reason to drop it, which only
    counts if it passes the rest, and the sentences for the tests set aside."""
    told = bench.recipe.set_aside.get(bench.task.pr, {})
    changes: dict[str, object] = {
        "set_aside": [{**item.model_dump(), "reason": told[item.test]} for item in result.set_aside]
    }
    if result.status == "valid" or result.drop_detail is not None:
        drop = bench.recipe.dropped_by_review.get(bench.task.pr)
        changes |= {
            "status": "dropped" if drop else "valid",
            "drop_reason": drop.reason if drop else None,
            "drop_detail": drop.detail if drop else None,
        }
    return Validation.model_validate({**result.model_dump(), **changes})


def _examine(bench: Bench, found: dict[str, object]) -> None:
    """Fill ``found`` with a Validation's fields, step by step. Raises _DropError at the first
    reason to drop the task."""
    recipe, language = bench.recipe, bench.recipe.language
    files = test_files(bench.test, language)
    found["tests"] = files
    if not files:
        raise _DropError("no_runnable_tests")
    looks = [_before(bench, files) for _ in range(BEFORE_RUNS)]
    not_loading = sorted({path for _, lost, _ in looks for path in lost})
    found["not_loading_before"] = not_loading
    after = [_after(bench, files) for _ in range(AFTER_RUNS)]
    # The tests of a file that did not load did not pass: name them by a run with the fix.
    members = {path: set(_after(bench, [path])) for path in not_loading}
    before = []
    for outcomes, lost, _ in looks:
        ids = {test_id for path in lost for test_id in members[path]}
        before.append({**outcomes, **dict.fromkeys(ids, "error")})
    if not classify(before, after)[0]:
        raise _DropError("no_f2p")
    after += [_after(bench, files) for _ in range(STEADY_RUNS)]
    found["after_runs"] = len(after)
    f2p, p2p, flaky = classify(before, after)
    known = {i for i in (*f2p, *p2p) if is_unsteady(i, recipe.unsteady_tests)}
    found["f2p"] = f2p = [i for i in f2p if i not in known]
    found["p2p"] = p2p = [i for i in p2p if i not in known]
    found["flaky_dropped"] = sorted({*flaky, *known})
    if not f2p:
        raise _DropError("no_f2p")
    everything = [*f2p, *p2p]
    told = recipe.set_aside.get(bench.task.pr, {})
    if unknown := told.keys() - {*everything, *flaky, *known}:
        raise ValueError(f"set aside, but not a test of this task: {', '.join(sorted(unknown))}")
    found["set_aside"] = [
        SetAside(test=i, group="f2p" if i in f2p else "p2p", reason=told[i])
        for i in everything
        if i in told
    ]
    found["f2p"] = f2p = [i for i in f2p if i not in told]
    found["p2p"] = p2p = [i for i in p2p if i not in told]
    if not f2p:
        raise _DropError("tests_beyond_statement")

    aside = {i.partition("::")[2] for i in everything if i in told}
    names = interface_names(language, without_tests(looks[0][2], aside), None)
    mutants = _run_mutants(bench, files, f2p)
    found["mutants"] = mutants
    weak = weak_tests(mutants)
    # With the fix, the tests set aside must pass too: results are also told with them.
    found["gold_resolves"] = _resolves(bench, files, bench.code, everything)
    found["empty_resolves"] = _resolves(bench, files, "", [*f2p, *p2p])
    found["profile_ok"] = _profiles_agree(bench)
    if bench.regression is not None:
        broken = _trial(bench, files, bench.regression, f2p, p2p, before[0])
        found["regression"] = broken
        weak = broken.resolves or bool(weak)
    labels = bench.task.labels.model_copy(
        update={"interface_note": bool(names), "weak_tests": weak}
    )
    bench.task = bench.task.model_copy(update={"interface_names": names, "labels": labels})
    if bench.partial is not None:
        incomplete = _trial(bench, files, bench.partial, f2p, p2p, before[0])
        found["incomplete_fix"] = incomplete
    if not found["gold_resolves"]:
        raise _DropError("gold_not_resolved")
    if found["empty_resolves"]:
        raise _DropError("empty_resolves")
    if not found["profile_ok"]:
        raise _DropError("profile_mismatch")
    if bench.partial is not None:
        if incomplete.resolves:
            raise _DropError("tests_do_not_pin_fix")
    elif bench.task.pr not in recipe.dropped_by_review:
        raise ValueError(f"recipes/partial-fixes needs an incomplete fix for {bench.task.id}")


def _notice(bench: Bench) -> str | None:
    task, credit = bench.task, bench.recipe.credit
    if credit is None:
        return None
    page = f"https://github.com/{task.repo}"
    return (
        f"This folder is made from {task.repo} ({page}):\n"
        f"- code.patch and test.patch are the changes of pull request {task.pr}\n"
        f"  ({page}/pull/{task.pr}), cut in two. They are licensed {credit.license},\n"
        f"  Copyright {credit.copyright}, under the license text below.\n"
        f"- The statement in task.json is the text of issue {task.issue}\n"
        f"  ({page}/issues/{task.issue}) and of its comments. It remains its authors'.\n\n"
        f"{credit.license_file} of {task.repo} at {task.base_sha}:\n\n"
        + file_at(task.repo, task.base_sha, credit.license_file)
    )


def _write(bench: Bench, result: Validation) -> Validation:
    store.update_task(bench.task)
    if notice := _notice(bench):
        store.write_bytes_atomic(store.task_dir(bench.task.id) / "NOTICE", notice.encode())
    store.write_validation(result)
    return result


def validate_task(task_id: str) -> Validation:
    """Run every check on the task and write the result into its folder."""
    store.refuse_frozen(task_id)
    return _validate(_bench(task_id))


def _validate(bench: Bench) -> Validation:
    found: dict[str, object] = {
        "schema_version": 1, "task_id": bench.task.id, "image_digest": bench.image, "f2p": [],
        "p2p": [], "flaky_dropped": [], "gold_resolves": None, "empty_resolves": None,
        "profile_ok": None, "mutants": [], "status": "valid", "drop_reason": None,
        "inputs": _inputs(bench),
    }  # fmt: skip
    try:
        _examine(bench, found)
    except _DropError as drop:
        found |= {"status": "dropped", "drop_reason": str(drop)}
    drop_by_review = bench.recipe.dropped_by_review.get(bench.task.pr)
    if found["status"] == "valid" and drop_by_review:
        found |= {
            "status": "dropped",
            "drop_reason": drop_by_review.reason,
            "drop_detail": drop_by_review.detail,
        }
    result = _write(bench, _with_review(Validation.model_validate(found), bench))
    store.write_timing(bench.task.id, bench.slowest)
    return result


def refresh(task_id: str, again: bool = False) -> tuple[Validation, bool]:
    """The task's validation, and whether tests were run for it: not if an earlier result
    rests on the same patches, image and settings."""
    store.refuse_frozen(task_id)
    bench = _bench(task_id)
    path = store.task_dir(task_id) / "validation.json"
    if not again and path.is_file():
        try:
            old = store.read_validation(task_id)
        except ValueError:  # written by an older version, in another layout
            return _validate(bench), True
        # One that a person dropped may lack the incomplete fix that a valid one needs.
        kept = bench.task.pr not in bench.recipe.dropped_by_review
        untried = old.drop_detail is not None and kept and old.incomplete_fix is None
        if old.inputs == _inputs(bench) and not untried:
            new = _with_review(old, bench)
            same = new == old and bench.task == store.read_task(task_id)[0]
            return (new if same else _write(bench, new)), False
    return _validate(bench), True


def task_ids(slug: str) -> list[str]:
    """The repo's tasks, by pull request number."""
    folder = config.REPO_ROOT / "tasks" / slug
    names = [path.name for path in folder.glob(f"{slug}-*") if path.is_dir()]
    return sorted(names, key=lambda name: int(name.rpartition("-")[2]))


def summary(slug: str) -> list[str]:
    """The counts over the repo's validated tasks, as lines of text."""
    results, missing = [], 0
    for task_id in task_ids(slug):
        if (store.task_dir(task_id) / "validation.json").is_file():
            results.append(store.read_validation(task_id))
        else:
            missing += 1
    valid = [result for result in results if result.status == "valid"]
    reasons = Counter(result.drop_reason or "" for result in results if result not in valid)
    tasks = [store.read_task(result.task_id)[0] for result in valid]
    agree = sum(bool(result.profile_ok) for result in valid)
    return [
        f"valid {len(valid)}",
        f"dropped {len(results) - len(valid)}",
        *(f"  {k} {n}" for k, n in sorted(reasons.items(), key=lambda r: (-r[1], r[0]))),
        f"not validated {missing}",
        "of the valid ones:",
        f"  fix resolves {sum(bool(result.gold_resolves) for result in valid)}",
        f"  no fix resolves {sum(bool(result.empty_resolves) for result in valid)}",
        f"  same outcomes in the agent's container {agree}",
        f"  weak tests {sum(task.labels.weak_tests is True for task in tasks)}",
        f"  no fault to test with {sum(task.labels.weak_tests is None for task in tasks)}",
        f"  note on names {sum(task.labels.interface_note for task in tasks)}",
        f"  with unsteady tests left out {sum(bool(result.flaky_dropped) for result in valid)}",
        f"  with tests set aside {sum(bool(result.set_aside) for result in valid)}",
    ]
