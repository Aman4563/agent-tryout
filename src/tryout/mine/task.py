"""From a repository's merged pull requests to the task files under ``tasks/<slug>/``."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections import Counter

from pydantic import Field

from tryout import config, store
from tryout.env.recipe import Recipe, load_recipe
from tryout.mine.github import PRRecord, fetch_merged_prs
from tryout.mine.select import filter_pr, qualifying_issue, source_files
from tryout.mine.split import (
    DiffError,
    SplitResult,
    gold_diff,
    has_colliding_paths,
    line_counts,
    parse_diff_files,
    rebuilds_merge,
    split_diff,
)
from tryout.mine.statement import (
    DIFF_REMOVED,
    StatementError,
    build_statement,
    solution_in_statement,
    title_was_changed,
)
from tryout.sandbox.workspace import mirror
from tryout.schema import Strict, TaskLabels, TaskSpec

GITHUB_USER = "Aman4563"  # the account whose stored sign-in reads GitHub


class MineReport(Strict):
    kept: int = 0
    dropped: dict[str, int] = Field(default_factory=dict)  # by reason


class _DropError(Exception):
    """This pull request passed the filters but cannot become a task."""


def _token() -> str:
    """The stored token of ``GITHUB_USER``. It is never written, printed or put in an error."""
    # With one of these set, gh could answer with another account's token.
    env = {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN")}
    try:
        token = subprocess.run(
            ["gh", "auth", "token", "--user", GITHUB_USER],
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
            env=env,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        token = ""
    if not token:
        raise RuntimeError(f"no GitHub sign-in stored for {GITHUB_USER} (gh auth login)") from None
    return token


def _solution_is_told(statement: str, split: SplitResult, source: set[str]) -> bool:
    """Judged on the whole code patch and on its source files alone: a long changelog or
    documentation change must not hide that the issue holds the fix."""
    program = "".join(f.text for f in parse_diff_files(split.code_patch) if f.path in source)
    return any(solution_in_statement(statement, patch) for patch in (split.code_patch, program))


def _build(pr: PRRecord, recipe: Recipe) -> tuple[TaskSpec, SplitResult]:
    """The task of a pull request the filters keep. Raises _DropError, DiffError or
    StatementError."""
    issue = qualifying_issue(pr)
    if issue is None:
        raise ValueError(f"pull request #{pr.number} has no issue to state")
    try:
        base_sha, diff = gold_diff(recipe.repo, pr.merge_commit_sha)
    except ValueError as error:
        raise error if isinstance(error, DiffError) else _DropError(DiffError.reason) from None
    split = split_diff(diff, recipe)
    # The filters judged GitHub's list of files. Where the merge commit holds only a part of
    # the pull request, as after a rebase of several commits, the two differ.
    listed = {f.path: (f.additions, f.deletions) for f in pr.files}
    if line_counts(diff) != listed:
        raise _DropError("diff_mismatch")
    if split.ambiguous:
        raise _DropError("ambiguous_split")
    if any(has_colliding_paths(recipe.repo, sha) for sha in (base_sha, pr.merge_commit_sha)):
        raise _DropError("colliding_paths")
    if not rebuilds_merge(recipe.repo, base_sha, pr.merge_commit_sha, split):
        raise _DropError("diff_mismatch")
    statement = build_statement(
        issue, pr.created_at, recipe.repo, pr.number,
        fix_shas=[pr.merge_commit_sha, *pr.commit_shas],
    )  # fmt: skip
    source = source_files(pr, recipe)
    paths = [f.path for f in source]
    spec = TaskSpec(
        schema_version=1,
        id=f"{recipe.slug}-{pr.number}",
        repo=recipe.repo,
        slug=recipe.slug,
        pr=pr.number,
        issue=issue.number,
        base_sha=base_sha,
        merge_sha=pr.merge_commit_sha,
        merged_at=pr.merged_at,
        issue_created_at=issue.created_at,
        first_commit_at=pr.first_commit_at,
        statement=statement,
        interface_names=[],
        src_lines=sum(f.additions + f.deletions for f in source),
        files=paths,
        labels=TaskLabels(
            ai_coauthored=False,  # the filters leave marked pull requests out
            solution_in_statement=_solution_is_told(statement, split, set(paths)),
            weak_tests=None,
            interface_note=False,
            hint=recipe.hinted_prs.get(pr.number),
        ),
    )
    return spec, split


def _refuse_frozen(slug: str) -> None:
    path = config.REPO_ROOT / "tasks" / "frozen.json"
    if path.is_file():
        frozen = json.loads(path.read_text(encoding="utf-8"))
        if any(repo["slug"] == slug for repo in frozen["repos"]):
            raise RuntimeError(f"the {slug} tasks are frozen and cannot be mined again")


def _remove_others(slug: str, kept: set[str]) -> None:
    """Remove the task folders of an earlier run that this one does not keep."""
    folder = config.REPO_ROOT / "tasks" / slug
    for path in folder.iterdir() if folder.is_dir() else ():
        if re.fullmatch(rf"{re.escape(slug)}-\d+", path.name) and path.name not in kept:
            shutil.rmtree(path)


def mine(slug: str) -> MineReport:
    """Write a task for each usable pull request in the recipe's window, and the log of all.

    The log, ``mine-log.jsonl``, has one line per pull request. The note "earlier_title" marks
    a task whose issue got a new title later, "diff_removed" one whose issue held a diff; an
    excluded pull request has the reviewer's reason as its note. A second run replaces the
    first: its log, and the tasks that are no longer kept. Frozen tasks are never touched.
    """
    recipe = load_recipe(slug)
    _refuse_frozen(recipe.slug)
    prs = fetch_merged_prs(recipe.repo, recipe.window_from, recipe.window_until, _token())
    mirror(recipe.repo)
    log: list[dict[str, object]] = []
    kept: set[str] = set()
    dropped: Counter[str] = Counter()
    for pr in prs:
        reason = filter_pr(pr, recipe).reason
        notes: list[str] = []
        if reason == "ok":
            try:
                spec, split = _build(pr, recipe)
            except _DropError as drop:
                reason = str(drop)
            except (DiffError, StatementError) as error:
                reason = error.reason
            else:
                store.write_task(spec, split.code_patch, split.test_patch)
                kept.add(spec.id)
                issue = qualifying_issue(pr)
                if issue and title_was_changed(issue, pr.created_at):
                    notes.append("earlier_title")
                if DIFF_REMOVED in spec.statement:
                    notes.append("diff_removed")
        elif reason == "excluded_by_review":
            notes.append(recipe.excluded_prs[pr.number])
        if reason != "ok":
            dropped[reason] += 1
        line = {"pr": pr.number, "keep": reason == "ok", "reason": reason}
        log.append(line | {"notes": notes} if notes else line)
    _remove_others(recipe.slug, kept)
    lines = "".join(json.dumps(line) + "\n" for line in log)
    path = config.REPO_ROOT / "tasks" / recipe.slug / "mine-log.jsonl"
    store.write_bytes_atomic(path, lines.encode("utf-8"))
    return MineReport(kept=len(kept), dropped=dict(dropped))
