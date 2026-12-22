import json
import traceback
from datetime import UTC, date, datetime
from typing import Any

import httpx
import pytest

from tests.unit.prs import page, recorded
from tryout.mine import github
from tryout.mine.github import IssueRef, PRRecord, fetch_merged_prs

SINCE, UNTIL = date(2026, 7, 1), date(2026, 12, 21)
TOKEN = "sentinel-token-value"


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
    query = "repo:pallets/click is:pr is:merged merged:2026-07-01..2026-12-21 sort:created-asc"
    assert [v["q"] for v in sent] == [query, query]
    assert all(r.headers["authorization"] == f"Bearer {TOKEN}" for r in requests)


def test_query_asks_for_what_the_filters_need() -> None:
    _, requests = _fetch(_search([]))
    query = json.loads(requests[0].content)["query"]
    for part in (
        "first: 50, after: $cursor",
        "files(first: 100)",
        "commits(last: 100) { totalCount",
        "oid message authoredDate",
        "number repository { nameWithOwner } createdAt title body lastEditedAt",
        "... on Commit { oid repository { nameWithOwner } }",
        "createdAt lastEditedAt isMinimized body",
        "closedByPullRequestsReferences(first: 50) { totalCount",
        "closings: timelineItems(itemTypes: [CLOSED_EVENT], first: 20) { totalCount",
        "timelineItems(itemTypes: [RENAMED_TITLE_EVENT], first: 20) { totalCount",
        "createdAt previousTitle",
        "firstCommit: commits(first: 1)",
        "closingIssuesReferences(first: 10) { totalCount",
        "comments(first: 100) { totalCount",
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
    assert (issue.number, issue.repo) == (3802, "pallets/click")
    assert issue.created_at == datetime(2026, 8, 28, 16, 16, 8, tzinfo=UTC)
    assert issue.title
    assert len(issue.comments) == 2
    assert all(c.author for c in issue.comments)
    assert issue.body_edited_at == datetime(2026, 8, 28, 20, 39, 6, tzinfo=UTC)
    assert [c.at for c in issue.title_changes] == [datetime(2026, 8, 28, 16, 36, 12, tzinfo=UTC)]
    assert issue.title_changes[0].previous != issue.title
    assert len(pr.commit_shas) == len(pr.commit_messages)
    assert all(len(sha) == 40 for sha in pr.commit_shas)


def test_bot_deleted_author_and_truncated_files() -> None:
    node = page(2)["data"]["search"]["nodes"][0]
    bot = {**node, "number": 1, "author": {"__typename": "Bot", "login": "pre-commit-ci"}}
    ghost = {**node, "number": 2, "author": None}
    ghost["files"] = {**node["files"], "totalCount": 101}
    # An empty object is what search returns for a result that is not a pull request.
    prs, _ = _fetch(_search([bot, {}, None, ghost], count=2))
    assert [(p.author_login, p.author_is_bot) for p in prs] == [
        ("pre-commit-ci", True),
        ("", False),
    ]
    assert [p.files_truncated for p in prs] == [False, True]


def test_cut_off_commit_list_is_reported() -> None:
    node = page(2)["data"]["search"]["nodes"][0]
    long = {**node, "commits": {**node["commits"], "totalCount": 101}}
    (short_pr,), _ = _fetch(_search([node]))
    (long_pr,), _ = _fetch(_search([long]))
    assert (short_pr.commits_truncated, long_pr.commits_truncated) == (False, True)


@pytest.mark.parametrize(
    ("listed_first", "fetched", "expected"),
    [
        ("2026-03-02", ["2026-03-01", "2026-03-03"], "2026-03-01"),
        ("2026-03-01", ["2026-03-02", "2026-03-03"], "2026-03-01"),
    ],
)
def test_first_commit_is_the_earliest_authored(
    listed_first: str, fetched: list[str], expected: str
) -> None:
    def commit(day: str) -> dict[str, Any]:
        return {"commit": {"oid": "a" * 40, "message": "m", "authoredDate": f"{day}T00:00:00Z"}}

    node = page(2)["data"]["search"]["nodes"][0]
    changed = {
        **node,
        "firstCommit": {"nodes": [commit(listed_first)]},
        "commits": {"totalCount": len(fetched), "nodes": [commit(d) for d in fetched]},
    }
    (pr,), _ = _fetch(_search([changed]))
    assert pr.first_commit_at == datetime.fromisoformat(f"{expected}T00:00:00+00:00")


def test_repeated_result_is_kept_once() -> None:
    node = page(2)["data"]["search"]["nodes"][0]
    prs, _ = _fetch(_search([node, node], count=1))
    assert len(prs) == 1


def test_search_over_1000_raises() -> None:
    with pytest.raises(ValueError, match="narrow the window"):
        _fetch(_search([], count=1001))


def test_fewer_results_than_counted_raise() -> None:
    node = page(2)["data"]["search"]["nodes"][0]
    with pytest.raises(RuntimeError, match="1 of 2"):
        _fetch(_search([node, node], count=2))


@pytest.mark.parametrize("cursor", [None, "same"])
def test_a_cursor_that_does_not_move_raises(cursor: str | None) -> None:
    stuck = _search([], count=1)
    stuck["data"]["search"]["pageInfo"] = {"hasNextPage": True, "endCursor": cursor}
    with pytest.raises(RuntimeError, match="cursor"):
        _fetch(stuck, stuck, stuck)


def test_a_missing_merge_commit_raises_and_names_the_pull_request() -> None:
    node = page(2)["data"]["search"]["nodes"][0]
    with pytest.raises(RuntimeError, match=f"#{node['number']} has no merge commit"):
        _fetch(_search([{**node, "mergeCommit": None}]))


def test_cut_off_closing_issues_and_comments_are_recorded() -> None:
    node = page(1)["data"]["search"]["nodes"]
    node = next(n for n in node if n["number"] == 3818)
    references = node["closingIssuesReferences"]
    issue = references["nodes"][0]
    long = {
        **issue,
        "comments": {**issue["comments"], "totalCount": 101},
        "timelineItems": {**issue["timelineItems"], "totalCount": 21},
    }
    cut = {**node, "closingIssuesReferences": {"totalCount": 11, "nodes": [long]}}
    (short_pr,), _ = _fetch(_search([node]))
    (long_pr,), _ = _fetch(_search([cut]))
    assert not short_pr.closing_issues_truncated
    assert not short_pr.closing_issues[0].comments_truncated
    assert long_pr.closing_issues_truncated
    assert long_pr.closing_issues[0].comments_truncated
    assert not short_pr.closing_issues[0].title_changes_truncated
    assert long_pr.closing_issues[0].title_changes_truncated


def test_a_comment_edit_is_recorded() -> None:
    node = next(n for n in page(1)["data"]["search"]["nodes"] if n["number"] == 3818)
    issue = node["closingIssuesReferences"]["nodes"][0]
    comment = {**issue["comments"]["nodes"][0], "lastEditedAt": "2026-09-01T00:00:00Z"}
    edited = {**issue, "comments": {"totalCount": 1, "nodes": [comment]}}
    changed = {**node, "closingIssuesReferences": {"totalCount": 1, "nodes": [edited]}}
    (pr,), _ = _fetch(_search([changed]))
    assert pr.closing_issues[0].comments[0].last_edited_at == datetime(2026, 9, 1, tzinfo=UTC)


def test_graphql_errors_raise_with_type_and_path() -> None:
    error = {"type": "RATE_LIMITED", "path": ["search", 0], "message": "API rate limit exceeded"}
    with pytest.raises(RuntimeError, match=r"RATE_LIMITED at search\.0: API rate limit exceeded"):
        _fetch({"errors": [error]})
    with pytest.raises(RuntimeError, match="boom"):
        _fetch({"errors": [{"message": "boom"}]})


@pytest.mark.parametrize("payload", [{"data": None}, {"data": {"search": None}}, {}])
def test_missing_data_raises(payload: dict[str, Any]) -> None:
    with pytest.raises(RuntimeError, match="no data"):
        _fetch(payload)


Outcome = int | type[httpx.TransportError] | dict[str, Any]


def _play(*outcomes: Outcome) -> tuple[list[PRRecord], list[httpx.Request]]:
    """Each request meets the next outcome: a status, a transport error or a 200 body."""
    remaining, seen = list(outcomes), []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        outcome = remaining.pop(0)
        if isinstance(outcome, int):
            return httpx.Response(outcome)
        if isinstance(outcome, dict):
            return httpx.Response(200, json=outcome)
        raise outcome("stalled", request=request)

    transport = httpx.MockTransport(handle)
    return fetch_merged_prs("pallets/click", SINCE, UNTIL, TOKEN, transport=transport), seen


@pytest.fixture(autouse=True)
def _no_retry_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(github, "RETRY_DELAY_S", 0)


@pytest.mark.parametrize("failure", [502, 503, 504, httpx.ReadTimeout, httpx.ConnectTimeout])
def test_transient_failure_is_retried_once(failure: Outcome) -> None:
    prs, requests = _play(failure, _search([]))
    assert prs == []
    assert len(requests) == 2
    assert requests[0].content == requests[1].content


def test_second_transient_failure_raises() -> None:
    with pytest.raises(httpx.HTTPStatusError):
        _play(502, 503, _search([]))
    with pytest.raises(httpx.ReadTimeout):
        _play(httpx.ReadTimeout, httpx.ReadTimeout, _search([]))


@pytest.mark.parametrize("failure", [401, 500])
def test_other_http_errors_are_not_retried(failure: int) -> None:
    with pytest.raises(httpx.HTTPStatusError):
        _play(failure, _search([]))


@pytest.mark.parametrize(
    "outcomes",
    [
        (401,),
        (502, 502),
        (httpx.ReadTimeout, httpx.ReadTimeout),
        (httpx.ConnectError,),
        ({"errors": [{"message": "no"}]},),
        ({"data": None},),
        (_search([{"number": 1}]),),  # a result without the fields asked for
        (_search([], count=1001),),
    ],
    ids=["401", "502", "timeout", "network", "graphql", "no data", "bad node", "too many"],
)
def test_errors_never_carry_the_token(outcomes: tuple[Outcome, ...]) -> None:
    with pytest.raises(Exception) as caught:  # every kind of failure
        _play(*outcomes)
    shown = "".join(traceback.format_exception(caught.value)) + repr(caught.value)
    assert TOKEN not in shown


def _issue_with(**changes: Any) -> IssueRef:
    node = next(n for n in page(1)["data"]["search"]["nodes"] if n["number"] == 3818)
    issue = {**node["closingIssuesReferences"]["nodes"][0], **changes}
    changed = {**node, "closingIssuesReferences": {"totalCount": 1, "nodes": [issue]}}
    (pr,), _ = _fetch(_search([changed]))
    return pr.closing_issues[0]


def test_hidden_comments_are_told_and_a_missing_value_is_unknown() -> None:
    base = {"author": None, "createdAt": "2026-09-01T00:00:00Z", "lastEditedAt": None, "body": ""}
    nodes = [{**base, "isMinimized": True}, {**base, "isMinimized": False}, base]
    issue = _issue_with(
        comments={"totalCount": 4, "nodes": [*nodes, {**base, "isMinimized": None}]}
    )
    assert [c.hidden for c in issue.comments] == [True, False, None, None]


def test_every_merged_fix_of_an_issue_is_recorded() -> None:
    at, repo = "2026-01-01T00:00:00Z", {"nameWithOwner": "pallets/click"}
    when = datetime(2026, 1, 1, tzinfo=UTC)
    references = [
        {"number": 1, "mergedAt": at, "repository": repo},
        {"number": 2, "mergedAt": None, "repository": repo},
        {"number": 3, "mergedAt": at, "repository": {"nameWithOwner": "a/click"}},
    ]
    pull = {"__typename": "PullRequest", "repository": repo}
    closers = [
        {**pull, "number": 1, "mergedAt": at},
        {**pull, "number": 4, "mergedAt": at},
        {**pull, "number": 5, "mergedAt": None},
        {"__typename": "Commit", "oid": "c" * 40, "repository": repo},
        {"__typename": "ProjectV2"},
        None,
    ]
    issue = _issue_with(
        closedByPullRequestsReferences={"totalCount": 3, "nodes": references},
        closings={"totalCount": 6, "nodes": [{"createdAt": at, "closer": c} for c in closers]},
    )
    assert [(f.pr, f.at, f.repo) for f in issue.fixes] == [
        (1, when, "pallets/click"),
        (3, when, "a/click"),
        (1, when, "pallets/click"),
        (4, when, "pallets/click"),
        (None, when, "pallets/click"),
    ]
    assert [f.sha for f in issue.fixes] == [None] * 4 + ["c" * 40]
    assert not issue.fixes_truncated
    for name in ("closedByPullRequestsReferences", "closings"):
        assert _issue_with(**{name: {"totalCount": 60, "nodes": []}}).fixes_truncated
