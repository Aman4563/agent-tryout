"""Hand-built and recorded pull requests for the miner tests."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from tryout.env.recipe import Recipe
from tryout.mine.github import FileChange, Fix, IssueRef, PRRecord, fetch_merged_prs

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "github"
T0 = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)
DIGEST = "python:3.12-slim@sha256:" + "0" * 64


def page(number: int) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(
        (FIXTURES / f"click-search-p{number}.json").read_text(encoding="utf-8")
    )
    return data


def recorded() -> dict[int, PRRecord]:
    """The fixture pages, parsed by the real client."""
    pages = iter([page(1), page(2)])
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json=next(pages)))
    prs = fetch_merged_prs(
        "pallets/click", date(2026, 7, 1), date(2026, 12, 21), "t", transport=transport
    )
    return {pr.number: pr for pr in prs}


def recipe(**changes: Any) -> Recipe:
    values: dict[str, Any] = {
        "repo": "pallets/click",
        "slug": "click",
        "language": "python",
        "window_from": date(2026, 1, 1),
        "window_until": date(2026, 12, 21),
        "base_image": DIGEST,
        "toolchain": {},
        "deps_files": ["pyproject.toml", "uv.lock"],
        "install": [],
        "prepare": [],
        "env": {},
        "test_cmd": "pytest --junitxml={junit} {tests}",
        "test_cmd_human": "pytest",
        "typecheck_cmd": None,
        "test_globs": ["tests/**"],
        "source_roots": ["src/click"],
        "tamper_globs": [],
        "protected_paths": [],
        "ignore_globs": [],
        "target_package": "click",
    }
    values.update(changes)
    return Recipe.model_validate(values)


def change(path: str, lines: int = 10) -> FileChange:
    return FileChange(path=path, additions=lines, deletions=0)


def issue(created_at: datetime = T0 - timedelta(days=1), number: int = 1) -> IssueRef:
    return IssueRef(
        number=number, repo="pallets/click", created_at=created_at, title="t", body="b", comments=[]
    )


def fix(
    number: int | None, at: datetime, repo: str = "pallets/click", sha: str | None = None
) -> Fix:
    return Fix(pr=number, sha=sha, at=at, repo=repo)


def pr(**changes: Any) -> PRRecord:
    """A pull request every filter keeps; ``changes`` breaks one rule at a time.

    As on GitHub, each issue it closes lists it among the issue's fixes.
    """
    values: dict[str, Any] = {
        "number": 1,
        "title": "Fix the parser",
        "author_login": "someone",
        "author_is_bot": False,
        "created_at": T0 + timedelta(hours=1),
        "merged_at": T0 + timedelta(days=1),
        "merge_commit_sha": "a" * 40,
        "body": "Fixes the parser.",
        "labels": [],
        "files": [change("src/click/core.py"), change("tests/test_core.py")],
        "commit_messages": ["Fix the parser"],
        "first_commit_at": T0,
        "closing_issues": [issue()],
    }
    values.update(changes)
    own = fix(values["number"], values["merged_at"])
    values["closing_issues"] = [
        i.model_copy(update={"fixes": [*i.fixes, own]}) for i in values["closing_issues"]
    ]
    return PRRecord.model_validate(values)
