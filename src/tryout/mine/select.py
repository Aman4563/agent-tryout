"""Which merged pull requests can become tasks, and why the others cannot."""

from __future__ import annotations

import re

from tryout.env.recipe import Recipe, matches_any
from tryout.mine.authorship import ai_markers
from tryout.mine.github import FileChange, IssueRef, PRRecord
from tryout.mine.markdown import TooComplexError
from tryout.schema import Strict

SOURCE_RE = re.compile(r"\.(py|pyi|ts|tsx|mts|cts|js|mjs)$")
# Documentation, changelogs, examples, repo automation and lockfiles: never source.
DOC_RE = re.compile(
    r"(\.md|\.mdx|\.rst|\.txt|\.lock|lock\.json|lock\.yaml)$"
    r"|(^|/)(docs?|changelog|CHANGES|\.github|\.changeset|examples?)(/|$)",
    re.IGNORECASE,
)
REVERT_OR_RELEASE_RE = re.compile(r"(?i)^(revert|release|bump version|prepare release)")
MIN_SOURCE_LINES = 3
MAX_SOURCE_LINES = 400
MAX_SOURCE_FILES = 8


class FilterResult(Strict):
    keep: bool
    reason: str


def source_files(pr: PRRecord, recipe: Recipe) -> list[FileChange]:
    """The changed files that are program source: not tests and not documentation."""
    return [
        f
        for f in pr.files
        if SOURCE_RE.search(f.path)
        and not DOC_RE.search(f.path)
        and not matches_any(f.path, recipe.test_globs)
    ]


def _early_issues(pr: PRRecord) -> list[IssueRef]:
    return [i for i in pr.closing_issues if i.created_at < pr.first_commit_at]


def qualifying_issue(pr: PRRecord) -> IssueRef | None:
    """The first closing issue, in GitHub's order, that was open before the work began.

    A pull request that is kept has only one.
    """
    return next(iter(_early_issues(pr)), None)


def _issue_reason(pr: PRRecord, issue: IssueRef, repo: str) -> str:
    """Whether another fix of ``issue`` was merged first, so that the code before this pull
    request already holds it.

    Judged from the issue's own list of fixes, which reaches outside the window mined, so the
    answer is the same for any window and order. Of two pull requests for one issue, both see
    both, and only the first merged is kept. A commit of the pull request itself that closed
    the issue is no other fix.
    """
    own = {pr.merge_commit_sha, *pr.commit_shas}
    fixes = [f for f in issue.fixes if f.repo.casefold() == repo.casefold() and f.sha not in own]
    if any(
        f.at < pr.merged_at or (f.at == pr.merged_at and f.pr is not None and f.pr < pr.number)
        for f in fixes
    ):
        return "issue_already_used"
    # A list that is cut off, or that lacks this pull request, proves no absence.
    listed = any(f.pr == pr.number for f in fixes)
    return "ok" if listed and not issue.fixes_truncated else "statement_cut_off"


def _reason(pr: PRRecord, recipe: Recipe) -> str:
    if pr.author_is_bot:
        return "bot_author"
    # A cut-off file list is over 100 files; nothing below can be judged from a part of it.
    if pr.files_truncated:
        return "size"
    if not any(matches_any(f.path, recipe.test_globs) for f in pr.files):
        return "no_tests"
    source = source_files(pr, recipe)
    if not source:
        return "no_source"
    lines = sum(f.additions + f.deletions for f in source)
    # With commits left unread, a mark or an earlier first commit could be missed.
    if (
        pr.commits_truncated
        or not MIN_SOURCE_LINES <= lines <= MAX_SOURCE_LINES
        or len(source) > MAX_SOURCE_FILES
    ):
        return "size"
    if any(f.path in recipe.deps_files for f in pr.files):
        return "lockfile_or_manifest"
    if REVERT_OR_RELEASE_RE.search(pr.title) or "release" in pr.labels:
        return "revert_or_release"
    if not pr.closing_issues:
        return "no_closing_issue"
    early = _early_issues(pr)
    if not early:
        # An issue left unread may be the early one, so a cut-off list proves no lateness.
        return "size" if pr.closing_issues_truncated else "issue_after_first_commit"
    try:
        if ai_markers(pr):
            return "ai_coauthored"
    except TooComplexError:
        return "statement_too_complex"
    if any(i.repo.casefold() != recipe.repo.casefold() for i in pr.closing_issues):
        return "foreign_issue"  # its number and links would be read as this repository's
    if pr.closing_issues_truncated:
        return "statement_cut_off"
    if len(early) > 1:
        return "several_issues"  # the statement holds one issue: a part of the change
    return _issue_reason(pr, early[0], recipe.repo)


def filter_pr(pr: PRRecord, recipe: Recipe) -> FilterResult:
    """Apply the filters in order; the first that matches names the reason.

    What a person excluded comes last: it only takes away what every rule would keep.
    """
    reason = _reason(pr, recipe)
    if reason == "ok" and pr.number in recipe.excluded_prs:
        reason = "excluded_by_review"
    return FilterResult(keep=reason == "ok", reason=reason)
