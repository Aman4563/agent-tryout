from datetime import timedelta
from typing import Any

import pytest

from tests.unit.prs import T0, change, issue, pr, recipe, recorded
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
    steps: list[tuple[str, dict[str, Any]]] = [
        ("bot_author", {"author_is_bot": False}),
        ("no_tests", {"files": [TEST]}),
        ("no_source", {"files": [TEST, change("src/click/core.py", 500), change("uv.lock")]}),
        ("size", {"files": [TEST, source, change("uv.lock")]}),
        ("lockfile_or_manifest", {"files": [TEST, source]}),
        ("revert_or_release", {"title": "Fix it"}),
        ("no_closing_issue", {"closing_issues": late}),
        ("issue_after_first_commit", {"closing_issues": [issue()]}),
        ("ai_coauthored", {"body": ""}),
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
    assert filter_pr(pr(**broken), recipe()).reason == "ok"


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
    assert filter_pr(early, recipe()).keep


def test_one_earlier_issue_is_enough_and_is_the_one_named() -> None:
    mixed = pr(closing_issues=[issue(T0 + timedelta(days=1), 2), issue(number=3), issue(number=4)])
    assert filter_pr(mixed, recipe()).keep
    chosen = qualifying_issue(mixed)
    assert chosen is not None
    assert chosen.number == 3
    recorded_choice = qualifying_issue(recorded()[3929])
    assert recorded_choice is not None
    assert recorded_choice.number == 3156
