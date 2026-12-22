from datetime import timedelta
from typing import Any

import pytest

from tests.unit.prs import T0, change, fix, issue, pr, recipe, recorded
from tryout.mine.github import Fix, IssueRef
from tryout.mine.select import filter_pr, qualifying_issue

TEST = change("tests/test_core.py")

CASES: dict[str, tuple[dict[str, Any], str]] = {
    "keep": ({}, "ok"),
    "bot": ({"author_is_bot": True}, "bot_author"),
    "no tests": ({"files": [change("src/click/core.py")]}, "no_tests"),
    "no source": ({"files": [TEST, change("docs/conf.py"), change("README.md")]}, "no_source"),
    "2 lines": ({"files": [TEST, change("src/click/core.py", 2)]}, "size"),
    "3 lines": ({"files": [TEST, change("src/click/core.py", 3)]}, "ok"),
    "400 lines": ({"files": [TEST, change("src/click/core.py", 400)]}, "ok"),
    "401 lines": ({"files": [TEST, change("src/click/core.py", 401)]}, "size"),
    "8 files": ({"files": [TEST, *(change(f"src/click/m{i}.py") for i in range(8))]}, "ok"),
    "9 files": ({"files": [TEST, *(change(f"src/click/m{i}.py") for i in range(9))]}, "size"),
    "file list cut off": ({"files_truncated": True}, "size"),
    "file list cut off, no tests seen": (
        {"files_truncated": True, "files": [change("src/click/core.py")]},
        "size",
    ),
    "commit list cut off": ({"commits_truncated": True}, "size"),
    "lockfile": (
        {"files": [TEST, change("src/click/core.py"), change("uv.lock")]},
        "lockfile_or_manifest",
    ),
    "revert": ({"title": "Revert the parser change"}, "revert_or_release"),
    "release title": ({"title": "release 8.5.1"}, "revert_or_release"),
    "bump version": ({"title": "Bump version to 9"}, "revert_or_release"),
    "prepare release": ({"title": "Prepare release 9.0"}, "revert_or_release"),
    "release label": ({"labels": ["release"]}, "revert_or_release"),
    "release mid-title": ({"title": "Fix the release notes"}, "ok"),
    "no issue": ({"closing_issues": []}, "no_closing_issue"),
    "late issue": (
        {"closing_issues": [issue(T0 + timedelta(minutes=1))]},
        "issue_after_first_commit",
    ),
    "ai": (
        {"commit_messages": ["Fix\n\nCo-authored-by: Claude <noreply@anthropic.com>"]},
        "ai_coauthored",
    ),
}


@pytest.mark.parametrize(("changes", "reason"), CASES.values(), ids=CASES)
def test_filters_table(changes: dict[str, Any], reason: str) -> None:
    result = filter_pr(pr(**changes), recipe())
    assert (result.keep, result.reason) == (reason == "ok", reason)


@pytest.mark.parametrize(
    ("number", "reason"),
    [
        (3929, "ok"),
        (3919, "no_source"),
        (3884, "no_closing_issue"),
        (3866, "lockfile_or_manifest"),
        (3818, "ok"),
        (3817, "no_tests"),
        (3769, "ok"),
        (3677, "no_closing_issue"),
        (3637, "ok"),
    ],
)
def test_filters_recorded_pull_requests(number: int, reason: str) -> None:
    assert filter_pr(recorded()[number], recipe()).reason == reason


def test_first_matching_reason_wins() -> None:
    """Start with every rule broken and mend them one at a time, in order."""
    source = change("src/click/core.py")
    late = [issue(T0 + timedelta(days=1))]
    foreign = issue(number=2).model_copy(update={"repo": "pallets/flask"})
    used = issue().model_copy(update={"fixes": [fix(9, T0)]})
    steps: list[tuple[str, dict[str, Any]]] = [
        ("bot_author", {"author_is_bot": False}),
        ("no_tests", {"files": [TEST]}),
        ("no_source", {"files": [TEST, change("src/click/core.py", 500), change("uv.lock")]}),
        ("size", {"files": [TEST, source, change("uv.lock")]}),
        ("lockfile_or_manifest", {"files": [TEST, source]}),
        ("revert_or_release", {"title": "Fix it"}),
        ("no_closing_issue", {"closing_issues": late}),
        (
            "issue_after_first_commit",
            {"closing_issues": [used, foreign], "closing_issues_truncated": True},
        ),
        ("ai_coauthored", {"body": ""}),
        ("foreign_issue", {"closing_issues": [used, issue(number=2)]}),
        ("statement_cut_off", {"closing_issues_truncated": False}),
        ("several_issues", {"closing_issues": [used]}),
        ("issue_already_used", {"closing_issues": [issue()]}),
    ]
    broken: dict[str, Any] = {
        "author_is_bot": True,
        "files": [],
        "title": "Revert",
        "closing_issues": [],
        "body": "🤖 Generated",
    }
    for reason, mend in steps:
        assert filter_pr(pr(**broken), recipe()).reason == reason
        broken.update(mend)
    reviewed = recipe(excluded_prs={1: "A comment explains the fix."})
    assert filter_pr(pr(**broken), reviewed).reason == "excluded_by_review"
    assert filter_pr(pr(author_is_bot=True), reviewed).reason == "bot_author"
    assert filter_pr(pr(**broken), recipe()).reason == "ok"


@pytest.mark.parametrize("others", [[], [issue()], [issue(T0 + timedelta(days=1))]])
def test_an_issue_of_another_repository_is_not_this_ones(others: list[IssueRef]) -> None:
    foreign = issue(number=2).model_copy(update={"repo": "pallets/flask"})
    for closing in ([foreign, *others], [*others, foreign]):
        assert filter_pr(pr(closing_issues=closing), recipe()).reason == "foreign_issue"
    same = issue().model_copy(update={"repo": "Pallets/Click"})
    assert filter_pr(pr(closing_issues=[same]), recipe()).keep


def test_a_text_that_takes_too_long_to_read_drops_the_pull_request() -> None:
    text = "x\n> # a\n" * 2_000
    for hostile in (pr(body=text), pr(commit_messages=[text])):
        assert filter_pr(hostile, recipe()).reason == "statement_too_complex"


def test_its_own_commits_do_not_use_up_an_issue() -> None:
    early = pr().merged_at - timedelta(hours=1)

    def reason(sha: str | None) -> str:
        known = issue().model_copy(update={"fixes": [fix(None, early, sha=sha)]})
        return filter_pr(
            pr(closing_issues=[known], commit_shas=["c" * 40, "d" * 40]), recipe()
        ).reason

    assert reason("d" * 40) == reason("a" * 40) == "ok"  # a commit of its own, its merge
    assert reason("e" * 40) == reason(None) == "issue_already_used"


def test_issue_created_after_first_commit_rejected() -> None:
    for created in (T0, T0 + timedelta(days=1)):
        late = pr(closing_issues=[issue(created)])
        assert filter_pr(late, recipe()).reason == "issue_after_first_commit"
        assert qualifying_issue(late) is None


def test_a_cut_off_issue_list_never_says_the_issue_came_late() -> None:
    late = [issue(T0 + timedelta(days=1))]
    cut = pr(closing_issues=late, closing_issues_truncated=True)
    assert filter_pr(cut, recipe()).reason == "size"
    early = pr(closing_issues=[issue()], closing_issues_truncated=True)
    assert filter_pr(early, recipe()).reason == "statement_cut_off"
    several = pr(closing_issues=[issue(), issue(number=2)], closing_issues_truncated=True)
    assert filter_pr(several, recipe()).reason == "statement_cut_off"


def test_several_earlier_issues_are_too_many_for_one_statement() -> None:
    assert filter_pr(pr(closing_issues=[issue(), issue(number=2)]), recipe()).reason == (
        "several_issues"
    )


def _used(*fixes: Fix, **more: Any) -> str:
    known = issue().model_copy(update={"fixes": list(fixes), **more})
    return filter_pr(pr(number=5, closing_issues=[known]), recipe()).reason


def test_an_issue_with_an_earlier_fix_is_used() -> None:
    merged = pr().merged_at
    second = timedelta(seconds=1)
    assert _used(fix(4, merged - second)) == "issue_already_used"
    assert _used(fix(9, merged - second)) == "issue_already_used"
    assert _used(fix(9, merged - timedelta(days=4000))) == "issue_already_used"
    assert _used(fix(None, merged - second)) == "issue_already_used"  # closed by a commit
    assert _used(fix(4, merged, "Pallets/Click")) == "issue_already_used"  # lower number first
    assert _used(fix(9, merged)) == "ok"
    assert _used(fix(4, merged + second)) == "ok"
    assert _used(fix(None, merged)) == "ok"  # its own merge can close the issue
    assert _used(fix(4, merged - second, "someone/click")) == "ok"


def test_of_two_pull_requests_for_one_issue_only_the_first_merged_is_kept() -> None:
    merged = pr().merged_at
    fixes = [fix(1, merged), fix(2, merged - timedelta(hours=1))]
    shared = issue().model_copy(update={"fixes": fixes})
    first = pr(number=2, merged_at=fixes[1].at, closing_issues=[shared])
    later = pr(number=1, closing_issues=[shared])
    for order in ([first, later], [later, first], [later]):
        reasons = {p.number: filter_pr(p, recipe()).reason for p in order}
        assert reasons == {
            n: r for n, r in {2: "ok", 1: "issue_already_used"}.items() if n in reasons
        }


def test_an_earlier_fix_is_never_ruled_out_from_a_partial_list() -> None:
    assert _used(fixes_truncated=True) == "statement_cut_off"
    earlier = fix(4, pr().merged_at - timedelta(1))
    assert _used(earlier, fixes_truncated=True) == "issue_already_used"
    # An issue that does not list the pull request itself may leave out others too.
    unlisted = pr().model_copy(update={"closing_issues": [issue()]})
    assert filter_pr(unlisted, recipe()).reason == "statement_cut_off"


def test_one_earlier_issue_is_enough_and_is_the_one_named() -> None:
    mixed = pr(closing_issues=[issue(T0 + timedelta(days=1), 2), issue(number=3)])
    assert filter_pr(mixed, recipe()).keep
    chosen = qualifying_issue(mixed)
    assert chosen is not None
    assert chosen.number == 3
    recorded_choice = qualifying_issue(recorded()[3929])
    assert recorded_choice is not None
    assert recorded_choice.number == 3156
