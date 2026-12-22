import json
from datetime import UTC, date, datetime
from typing import Any

import httpx
import pytest

from tests.unit.prs import page, recorded
from tryout.mine.github import PRRecord, fetch_merged_prs

SINCE, UNTIL = date(2026, 7, 1), date(2026, 12, 21)
TOKEN = "not-a-real-token"


def _fetch(*pages: dict[str, Any]) -> tuple[list[PRRecord], list[httpx.Request]]:
    remaining, seen = list(pages), []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=remaining.pop(0))

    prs = fetch_merged_prs(
        "pallets/click", SINCE, UNTIL, TOKEN, transport=httpx.MockTransport(handle)
    )
    return prs, seen


def _search(nodes: list[Any], count: int | None = None) -> dict[str, Any]:
    return {
        "data": {
            "search": {
                "issueCount": len(nodes) if count is None else count,
                "pageInfo": {"hasNextPage": False, "endCursor": None},
                "nodes": nodes,
            }
        }
    }


def test_pagination_follows_cursor() -> None:
    first, second = page(1), page(2)
    prs, requests = _fetch(first, second)
    expected = [n["number"] for p in (first, second) for n in p["data"]["search"]["nodes"]]
    assert [p.number for p in prs] == expected
    sent = [json.loads(r.content)["variables"] for r in requests]
    assert [v["cursor"] for v in sent] == [None, first["data"]["search"]["pageInfo"]["endCursor"]]
    query = "repo:pallets/click is:pr is:merged merged:2026-07-01..2026-12-21"
    assert [v["q"] for v in sent] == [query, query]
    assert all(r.headers["authorization"] == f"Bearer {TOKEN}" for r in requests)


def test_query_asks_for_what_the_filters_need() -> None:
    _, requests = _fetch(_search([]))
    query = json.loads(requests[0].content)["query"]
    for part in (
        "first: 50, after: $cursor",
        "files(first: 100)",
        "commits(last: 30)",
        "firstCommit: commits(first: 1)",
        "closingIssuesReferences(first: 3)",
        "comments(first: 50)",
        "labels(",
    ):
        assert part in query


def test_recorded_pull_request_is_parsed() -> None:
    pr = recorded()[3818]
    assert pr.title == "Fix race condition on `KeyboardInterrupt` in `Command.main()`"
    assert (pr.author_login, pr.author_is_bot) == ("kdeldycke", False)
    assert len(pr.merge_commit_sha) == 40
    assert pr.first_commit_at == datetime(2026, 8, 31, 13, 49, 23, tzinfo=UTC)
    assert [f.path for f in pr.files] == [
        "CHANGES.md",
        "docs/exceptions.md",
        "src/click/core.py",
        "tests/test_abort_interrupt.py",
    ]
    assert not pr.files_truncated
    assert pr.commit_messages
    (issue,) = pr.closing_issues
    assert issue.number == 3802
    assert issue.created_at == datetime(2026, 8, 28, 16, 16, 8, tzinfo=UTC)
    assert issue.title
    assert len(issue.comments) == 2
    assert all(c.author for c in issue.comments)


def test_bot_deleted_author_and_truncated_files() -> None:
    node = page(2)["data"]["search"]["nodes"][0]
    bot = {**node, "number": 1, "author": {"__typename": "Bot", "login": "pre-commit-ci"}}
    ghost = {**node, "number": 2, "author": None}
    ghost["files"] = {**node["files"], "totalCount": 101}
    # An empty object is what search returns for a result that is not a pull request.
    prs, _ = _fetch(_search([bot, {}, None, ghost]))
    assert [(p.author_login, p.author_is_bot) for p in prs] == [
        ("pre-commit-ci", True),
        ("", False),
    ]
    assert [p.files_truncated for p in prs] == [False, True]


def test_repeated_result_is_kept_once() -> None:
    node = page(2)["data"]["search"]["nodes"][0]
    prs, _ = _fetch(_search([node, node]))
    assert len(prs) == 1


def test_search_over_1000_raises() -> None:
    with pytest.raises(ValueError, match="narrow the window"):
        _fetch(_search([], count=1001))
    assert _fetch(_search([], count=1000))[0] == []


def test_graphql_errors_raise() -> None:
    with pytest.raises(RuntimeError, match="rate limit"):
        _fetch({"errors": [{"message": "API rate limit exceeded"}]})


def test_http_error_raises() -> None:
    transport = httpx.MockTransport(lambda _: httpx.Response(502))
    with pytest.raises(httpx.HTTPStatusError):
        fetch_merged_prs("pallets/click", SINCE, UNTIL, TOKEN, transport=transport)
