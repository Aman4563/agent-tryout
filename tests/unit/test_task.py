"""Mining end to end, on a local repository and hand-built pull requests."""

import json
import subprocess
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from tests.unit.gitutil import commit_all, git
from tests.unit.prs import T0, change, fix, issue, pr, recipe
from tryout import config, store
from tryout.cli import app
from tryout.mine import task
from tryout.mine.github import IssueRef, PRRecord
from tryout.sandbox.workspace import mirror

SECRET = "gho_" + "Zq7" * 12


@pytest.fixture
def src(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(config, "MIRRORS", tmp_path / "mirrors")
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path / "root")
    root = tmp_path / "src"
    (root / "src/click").mkdir(parents=True)
    (root / "tests").mkdir()
    git(root, "init", "-q", "-b", "main")
    (root / "src/click/core.py").write_text("one\n")
    (root / "tests/test_core.py").write_text("one\n")
    commit_all(root, "base")
    return root


def merged(root: Path, number: int, files: dict[str, str | None], **more: Any) -> PRRecord:
    """Commit ``files`` as one merge and return its pull request."""
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if text is None:
            path.unlink()
        else:
            path.write_text(text)
    commit_all(root, f"pr {number}")
    stat = git(root, "diff", "--numstat", "-z", "HEAD^", "HEAD").split("\0")[:-1]
    changes = [
        {"path": p, "additions": int(a), "deletions": int(d)}
        for a, d, p in (line.split("\t") for line in stat)
    ]
    sha = git(root, "rev-parse", "HEAD").strip()
    return pr(number=number, merge_commit_sha=sha, files=changes, **more)


FIX: dict[str, str | None] = {
    "src/click/core.py": "one\ntwo two two\nthree three\nfour four\n",
    "tests/test_core.py": "two\n",
}


@pytest.fixture
def run(src: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    def call(*prs: PRRecord, **changes: Any) -> task.MineReport:
        monkeypatch.setattr(task, "load_recipe", lambda slug: recipe(**changes))
        monkeypatch.setattr(task, "_token", lambda: SECRET)
        monkeypatch.setattr(task, "fetch_merged_prs", lambda *a, **k: list(prs))
        monkeypatch.setattr(task, "mirror", lambda repo: mirror(repo, str(src)))
        return task.mine("click")

    return call


def log() -> list[dict[str, Any]]:
    path = config.REPO_ROOT / "tasks/click/mine-log.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_mine_writes_the_task_and_the_log(src: Path, run: Any) -> None:
    base = git(src, "rev-parse", "HEAD").strip()
    kept = merged(src, 7, FIX)
    report = run(kept, pr(number=8, closing_issues=[]), pr(number=9, author_is_bot=True))
    assert report == task.MineReport(kept=1, dropped={"no_closing_issue": 1, "bot_author": 1})
    assert log() == [
        {"pr": 7, "keep": True, "reason": "ok"},
        {"pr": 8, "keep": False, "reason": "no_closing_issue"},
        {"pr": 9, "keep": False, "reason": "bot_author"},
    ]
    spec, code, test = store.read_task("click-7")
    assert (spec.base_sha, spec.merge_sha) == (base, kept.merge_commit_sha)
    assert (spec.pr, spec.issue, spec.statement) == (7, 1, "t\n\nb")
    assert (spec.files, spec.src_lines) == (["src/click/core.py"], 3)
    assert not spec.labels.solution_in_statement and not spec.labels.ai_coauthored
    assert spec.labels.weak_tests is None and spec.interface_names == []
    assert "+two two two" in code and "tests/" not in code
    assert "+two\n" in test and "src/" not in test
    assert sorted(p.name for p in store.task_dir("click-7").iterdir()) == [
        "code.patch", "task.json", "test.patch",
    ]  # fmt: skip


def test_the_solution_label_is_not_hidden_by_documentation(src: Path, run: Any) -> None:
    told = issue().model_copy(update={"body": "Add `two two two` and `three three`."})
    docs = "".join(f"a line of documentation {i}\n" for i in range(9))
    run(merged(src, 7, {**FIX, "docs/a.md": docs}, closing_issues=[told]))
    assert store.read_task("click-7")[0].labels.solution_in_statement


def test_ids_of_the_fix_leave_the_statement(src: Path, run: Any) -> None:
    told = issue().model_copy(update={"body": "Fixed in " + "ab" * 6})
    run(merged(src, 7, FIX, closing_issues=[told], commit_shas=["ab" * 20]))
    assert store.read_task("click-7")[0].statement == "t\n\nFixed in [commit removed]"


@pytest.mark.parametrize(
    ("files", "more", "reason"),
    [
        ({"src/click/testing.py": "x\n"}, {}, "ambiguous_split"),
        ({"docs/a\u202eb.md": "x\n"}, {}, "unsafe_path"),
        ({"docs/a.md": "x\n", "docs/A.MD/b.md": None}, {}, "colliding_paths"),
        ({}, {"files": [change("src/click/core.py", 3), change("tests/a.py", 1)]}, "diff_mismatch"),
        ({}, {"closing_issues_truncated": True}, "statement_cut_off"),
        ({}, {"closing_issues": [issue().model_copy(update={"comments_truncated": True})]},
         "statement_cut_off"),
        ({}, {"closing_issues": [
            issue().model_copy(update={"body_edited_at": T0 + timedelta(days=9)})]},
         "statement_edited"),
        ({}, {"merge_commit_sha": "f" * 40}, "unreadable_diff"),
        ({}, {"merge_commit_sha": "--output=x"}, "unreadable_diff"),
    ],
)  # fmt: skip
def test_what_cannot_be_told_is_logged_and_not_written(
    src: Path, run: Any, files: dict[str, str | None], more: dict[str, Any], reason: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    if reason == "colliding_paths":  # this disk may not hold both names
        monkeypatch.setattr(task, "has_colliding_paths", lambda repo, sha: True)
        files = {}
    closing = {k: v for k, v in more.items() if k.startswith("closing")}
    record = merged(src, 7, {**FIX, **files}, **closing)
    record = record.model_copy(update={k: v for k, v in more.items() if k not in closing})
    assert run(record).dropped == {reason: 1}
    assert log() == [{"pr": 7, "keep": False, "reason": reason}]
    assert not store.task_dir("click-7").exists()


def test_the_log_shows_that_an_earlier_title_was_used(src: Path, run: Any) -> None:
    change_ = {"at": T0 + timedelta(days=9), "previous": "before"}
    renamed = IssueRef.model_validate({**issue().model_dump(), "title_changes": [change_]})
    run(merged(src, 7, FIX, closing_issues=[renamed]))
    assert log() == [{"pr": 7, "keep": True, "reason": "ok", "notes": ["earlier_title"]}]
    assert store.read_task("click-7")[0].statement == "before\n\nb"


def test_the_result_does_not_depend_on_the_order(src: Path, run: Any) -> None:
    first, later = T0 + timedelta(days=1), T0 + timedelta(days=2)
    shared = issue().model_copy(update={"fixes": [fix(8, later), fix(7, first)]})
    one = merged(src, 7, FIX, closing_issues=[shared], merged_at=first)
    more = {"src/click/core.py": "1\n2\n3\n4\n", "tests/test_core.py": "3\n"}
    two = merged(src, 8, more, closing_issues=[shared], merged_at=later)
    reasons = []
    for order in ([one, two], [two, one], [two]):
        run(*order)
        reasons.append({line["pr"]: line["reason"] for line in log()})
    both = {7: "ok", 8: "issue_already_used"}
    assert reasons == [both, both, {8: "issue_already_used"}]


def test_patches_that_do_not_rebuild_the_merge_are_not_written(
    src: Path, run: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(task, "rebuilds_merge", lambda *a: False)
    assert run(merged(src, 7, FIX)).dropped == {"diff_mismatch": 1}


def test_a_second_run_replaces_the_first(src: Path, run: Any) -> None:
    first = merged(src, 7, FIX)
    run(first)
    notes = config.REPO_ROOT / "tasks/click/notes"
    notes.mkdir()
    run(first)
    assert len(log()) == 1
    run(first.model_copy(update={"author_is_bot": True}))
    assert [line["reason"] for line in log()] == ["bot_author"]
    assert not store.task_dir("click-7").exists()
    assert notes.is_dir()


def test_an_old_validation_goes_when_the_task_changes(src: Path, run: Any) -> None:
    record = merged(src, 7, FIX)
    run(record)
    validation = store.task_dir("click-7") / "validation.json"
    validation.write_text("{}")
    run(record)
    assert validation.exists()
    told = [i.model_copy(update={"body": "new"}) for i in record.closing_issues]
    run(record.model_copy(update={"closing_issues": told}))
    assert not validation.exists()


def test_a_reviewed_exclusion_is_logged_with_its_reason(src: Path, run: Any) -> None:
    run(merged(src, 7, FIX), excluded_prs={7: "A comment explains the fix."})
    assert log() == [
        {
            "pr": 7,
            "keep": False,
            "reason": "excluded_by_review",
            "notes": ["A comment explains the fix."],
        }
    ]
    assert not store.task_dir("click-7").exists()


def test_a_reviewed_hint_is_kept_with_the_task(src: Path, run: Any) -> None:
    record = merged(src, 7, FIX)
    run(record, hinted_prs={7: "A comment names the cause.", 8: "Another."})
    assert store.read_task("click-7")[0].labels.hint == "A comment names the cause."
    assert log() == [{"pr": 7, "keep": True, "reason": "ok"}]
    run(record, hinted_prs={8: "Another."})
    assert store.read_task("click-7")[0].labels.hint is None


def test_the_log_shows_that_a_diff_was_removed(src: Path, run: Any) -> None:
    told = issue().model_copy(update={"body": "```diff\n-a\n+b\n```"})
    run(merged(src, 7, FIX, closing_issues=[told]))
    assert log() == [{"pr": 7, "keep": True, "reason": "ok", "notes": ["diff_removed"]}]


def test_frozen_tasks_are_never_mined_again(src: Path, run: Any) -> None:
    folder = config.REPO_ROOT / "tasks"
    folder.mkdir(parents=True)
    (folder / "frozen.json").write_text('{"repos": [{"slug": "click"}]}')
    with pytest.raises(RuntimeError, match="frozen"):
        run(merged(src, 7, FIX))
    assert not (folder / "click").exists()


def _fake_gh(folder: Path, script: str, monkeypatch: pytest.MonkeyPatch) -> None:
    folder.mkdir()
    program = folder / "gh"
    program.write_text(f"#!/bin/sh\n{script}\n")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}:/usr/bin:/bin")


def test_the_token_comes_from_the_named_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GH_TOKEN", "other")
    monkeypatch.setenv("GITHUB_TOKEN", "other")
    script = (
        '[ "$*" = "auth token --user Aman4563" ] && [ -z "$GH_TOKEN$GITHUB_TOKEN" ] '
        f"&& echo {SECRET}"
    )
    _fake_gh(tmp_path / "bin", script, monkeypatch)
    assert task._token() == SECRET


@pytest.mark.parametrize("script", [f"echo {SECRET}; echo {SECRET} >&2; exit 1", "exit 0"])
def test_a_failed_token_read_shows_nothing_of_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str
) -> None:
    _fake_gh(tmp_path / "bin", script, monkeypatch)
    with pytest.raises(RuntimeError) as caught:
        task._token()
    assert SECRET not in repr(caught.value)
    assert caught.value.__cause__ is None and caught.value.__suppress_context__


@pytest.mark.parametrize(
    "failure",
    [httpx.ConnectError("no route"), RuntimeError("GitHub GraphQL: x"), ValueError("narrow"), None],
)
def test_the_command_prints_counts_and_never_the_token(
    src: Path, run: Any, monkeypatch: pytest.MonkeyPatch, failure: Exception | None
) -> None:
    record = merged(src, 7, FIX)
    run(record)

    def fetch(*args: object) -> list[PRRecord]:
        assert SECRET in args
        if failure:
            raise failure
        return [record, pr(number=8, closing_issues=[]), pr(number=9, closing_issues=[])]

    monkeypatch.setattr(task, "fetch_merged_prs", fetch)
    result = CliRunner().invoke(app, ["mine", "click"])
    if failure:
        assert result.exit_code == 1 and str(failure) in result.output
    else:
        assert result.exit_code == 0, result.output
        assert result.output == "kept 1\ndropped 2\n  no_closing_issue 2\n"
    assert SECRET not in result.output
    for path in config.REPO_ROOT.rglob("*"):
        assert path.is_dir() or SECRET not in path.read_text(encoding="utf-8")


def test_an_unknown_recipe_is_a_plain_error(src: Path) -> None:
    for slug in ("nothing", "../x"):
        result = CliRunner().invoke(app, ["mine", slug])
        assert result.exit_code == 1 and isinstance(result.exception, SystemExit)


def test_git_is_only_given_checked_ids(src: Path) -> None:
    from tryout.mine.split import SplitResult, has_colliding_paths, rebuilds_merge

    empty = SplitResult(code_patch="", test_patch="", ambiguous=[])
    with pytest.raises(ValueError, match="commit"):
        rebuilds_merge("o/r", "--all", "a" * 40, empty)
    with pytest.raises(ValueError, match="commit"):
        has_colliding_paths("o/r", "--all")


def test_colliding_paths_are_found(src: Path) -> None:
    from tryout.mine.split import has_colliding_paths

    def tree(*paths: str) -> str:
        blob = git(src, "rev-parse", "HEAD:tests/test_core.py").strip()
        git(src, "read-tree", "--empty")
        for path in paths:
            git(
                src,
                "-c",
                "core.precomposeunicode=false",
                "update-index",
                "--add",
                "--cacheinfo",
                f"100644,{blob},{path}",
            )
        made = git(src, "write-tree").strip()
        return git(src, "commit-tree", made, "-m", "x").strip()

    commits = {
        tree("a.py", "A.py"): True,
        tree("a/x", "A/y"): True,
        tree("caf\u00e9", "cafe\u0301"): True,
        tree("a", "A/y"): True,
        tree("a/x", "a/y", "b/x", "ab"): False,
    }
    for number, sha in enumerate(commits):
        git(src, "update-ref", f"refs/heads/t{number}", sha)
    mirror("o/r", str(src))
    assert {sha: has_colliding_paths("o/r", sha) for sha in commits} == commits


def test_the_two_patches_must_give_the_merge(src: Path) -> None:
    from tryout.mine.split import gold_diff, rebuilds_merge, split_diff

    record = merged(src, 7, FIX)
    mirror("o/r", str(src))
    base, diff = gold_diff("o/r", record.merge_commit_sha)
    split = split_diff(diff, recipe())
    before = subprocess.run(
        ["find", str(config.MIRRORS), "-type", "f"], capture_output=True, check=True
    ).stdout
    assert rebuilds_merge("o/r", base, record.merge_commit_sha, split)
    for change_ in ({"test_patch": ""}, {"code_patch": split.test_patch}, {"code_patch": "x"}):
        broken = split.model_copy(update=change_)
        assert not rebuilds_merge("o/r", base, record.merge_commit_sha, broken)
    after = subprocess.run(
        ["find", str(config.MIRRORS), "-type", "f"], capture_output=True, check=True
    ).stdout
    assert before == after
