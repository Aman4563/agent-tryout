"""Merged pull requests from GitHub's GraphQL search.

Every string returned here (titles, bodies, comments, commit messages, paths) was written by
third parties. It is data: nothing in it is executed, interpolated into a query or followed.
"""

from __future__ import annotations

import time
from datetime import date, datetime
from typing import Any

import httpx
from pydantic import Field

from tryout.schema import Strict

API_URL = "https://api.github.com/graphql"
SEARCH_LIMIT = 1000  # GitHub's search returns at most this many results
REQUEST_TIMEOUT_S = 120.0
TRANSIENT_STATUSES = frozenset({502, 503, 504})  # tried once more, as is a timeout
RETRY_DELAY_S = 2.0

QUERY = """
query($q: String!, $cursor: String) {
  search(query: $q, type: ISSUE, first: 50, after: $cursor) {
    issueCount
    pageInfo { hasNextPage endCursor }
    nodes {
      ... on PullRequest {
        number title createdAt mergedAt body
        author { __typename login }
        mergeCommit { oid }
        labels(first: 20) { nodes { name } }
        files(first: 100) { totalCount nodes { path additions deletions } }
        firstCommit: commits(first: 1) { nodes { commit { authoredDate } } }
        commits(last: 100) { totalCount nodes { commit { oid message authoredDate } } }
        closingIssuesReferences(first: 10) { totalCount
          nodes {
            number repository { nameWithOwner } createdAt title body lastEditedAt
            comments(first: 100) { totalCount
              nodes { author { login } createdAt lastEditedAt isMinimized body }
            }
            timelineItems(itemTypes: [RENAMED_TITLE_EVENT], first: 20) { totalCount
              nodes { ... on RenamedTitleEvent { createdAt previousTitle } }
            }
            closedByPullRequestsReferences(first: 50) { totalCount
              nodes { number mergedAt repository { nameWithOwner } }
            }
            closings: timelineItems(itemTypes: [CLOSED_EVENT], first: 20) { totalCount
              nodes { ... on ClosedEvent { createdAt closer { __typename
                ... on PullRequest { number mergedAt repository { nameWithOwner } }
                ... on Commit { oid repository { nameWithOwner } }
              } } }
            }
          }
        }
      }
    }
  }
}
"""


class FileChange(Strict):
    path: str
    additions: int
    deletions: int


class Comment(Strict):
    author: str
    created_at: datetime
    body: str
    last_edited_at: datetime | None = None
    hidden: bool | None = None  # by a maintainer; None when GitHub did not say


class TitleChange(Strict):
    at: datetime
    previous: str  # the title until then


class Fix(Strict):
    """A merged pull request that closes an issue, or a commit that closed it."""

    pr: int | None  # None for a commit
    sha: str | None = None  # of a commit
    at: datetime  # when it was merged, or closed the issue
    repo: str


class IssueRef(Strict):
    number: int
    repo: str  # a pull request can close an issue of another repository
    created_at: datetime
    title: str
    body: str
    comments: list[Comment]
    comments_truncated: bool = False  # the issue has more comments than were fetched
    body_edited_at: datetime | None = None  # the last time
    title_changes: list[TitleChange] = Field(default_factory=list)
    title_changes_truncated: bool = False
    fixes: list[Fix] = Field(default_factory=list)  # one can be listed twice
    fixes_truncated: bool = False


class PRRecord(Strict):
    number: int
    title: str
    author_login: str  # "" when the account was deleted
    author_is_bot: bool
    created_at: datetime
    merged_at: datetime
    merge_commit_sha: str
    body: str
    labels: list[str]
    files: list[FileChange]
    files_truncated: bool = False  # the pull request changes more files than were fetched
    commit_messages: list[str]  # the last 100 commits
    commit_shas: list[str] = Field(default_factory=list)  # of the same commits
    commits_truncated: bool = False  # the pull request has more commits than were fetched
    first_commit_at: datetime  # the earliest authoring time among the commits fetched
    closing_issues: list[IssueRef]
    closing_issues_truncated: bool = False  # it closes more issues than were fetched


def search_query(repo: str, since: date, until: date) -> str:
    # Sorted by creation, so a pull request merged while paging lands after the pages read.
    window = f"merged:{since.isoformat()}..{until.isoformat()}"
    return f"repo:{repo} is:pr is:merged {window} sort:created-asc"


def _nodes(connection: dict[str, Any] | None) -> list[dict[str, Any]]:
    return [node for node in (connection or {}).get("nodes") or [] if node]


def _login(author: dict[str, Any] | None) -> str:
    return str((author or {}).get("login") or "")


def _cut_off(connection: dict[str, Any] | None) -> bool:
    return bool((connection or {}).get("totalCount", 0) > len(_nodes(connection)))


def _fixes(node: dict[str, Any]) -> list[Fix]:
    """The merged pull requests linked to an issue, and what closed it each time.

    Neither list is enough: an issue closed and opened again can lose its first link, and an
    issue closed by hand has no closer.
    """
    pulls = _nodes(node["closedByPullRequestsReferences"])
    fixes = [(p["number"], None, p["mergedAt"], p) for p in pulls]
    for event in _nodes(node["closings"]):
        closer = event["closer"] or {}
        if closer.get("__typename") == "PullRequest":
            fixes.append((closer["number"], None, closer["mergedAt"], closer))
        elif closer.get("__typename") == "Commit":
            fixes.append((None, closer["oid"], event["createdAt"], closer))
    return [
        Fix(pr=number, sha=sha, at=at, repo=source["repository"]["nameWithOwner"])
        for number, sha, at, source in fixes
        if at
    ]


def _issue(node: dict[str, Any]) -> IssueRef:
    return IssueRef(
        number=node["number"],
        repo=node["repository"]["nameWithOwner"],
        created_at=node["createdAt"],
        title=node["title"],
        body=node["body"] or "",
        comments=[
            Comment(
                author=_login(c["author"]) or "ghost",  # GitHub's name for a deleted account
                created_at=c["createdAt"],
                body=c["body"] or "",
                last_edited_at=c["lastEditedAt"],
                hidden=c.get("isMinimized"),
            )
            for c in _nodes(node["comments"])
        ],
        comments_truncated=_cut_off(node["comments"]),
        body_edited_at=node["lastEditedAt"],
        title_changes=[
            TitleChange(at=t["createdAt"], previous=t["previousTitle"])
            for t in _nodes(node["timelineItems"])
        ],
        title_changes_truncated=_cut_off(node["timelineItems"]),
        fixes=_fixes(node),
        fixes_truncated=_cut_off(node["closedByPullRequestsReferences"])
        or _cut_off(node["closings"]),
    )


def _record(node: dict[str, Any]) -> PRRecord:
    if not (node["mergeCommit"] or {}).get("oid"):
        raise RuntimeError(f"pull request #{node['number']} has no merge commit")
    author = node["author"]
    login = _login(author)
    files = _nodes(node["files"])
    commits = [c["commit"] for c in _nodes(node["commits"])]
    # The first-listed commit is not always the oldest, and may be outside the last 100.
    authored = [
        datetime.fromisoformat(c["authoredDate"])
        for c in commits + [c["commit"] for c in _nodes(node["firstCommit"])]
    ]
    return PRRecord(
        number=node["number"],
        title=node["title"],
        author_login=login,
        author_is_bot=(author or {}).get("__typename") == "Bot" or login.endswith("[bot]"),
        created_at=node["createdAt"],
        merged_at=node["mergedAt"],
        merge_commit_sha=node["mergeCommit"]["oid"],
        body=node["body"] or "",
        labels=[label["name"] for label in _nodes(node["labels"])],
        files=[
            FileChange(path=f["path"], additions=f["additions"], deletions=f["deletions"])
            for f in files
        ],
        files_truncated=_cut_off(node["files"]),
        commit_messages=[c["message"] for c in commits],
        commit_shas=[c["oid"] for c in commits],
        commits_truncated=_cut_off(node["commits"]),
        # A pull request with no commits left has no files either, so no filter relies on this.
        first_commit_at=min(authored, default=node["createdAt"]),
        closing_issues=[_issue(i) for i in _nodes(node["closingIssuesReferences"])],
        closing_issues_truncated=_cut_off(node["closingIssuesReferences"]),
    )


def _post(client: httpx.Client, body: dict[str, Any]) -> httpx.Response:
    """POST ``body``, once more after a timeout or a gateway failure."""
    try:
        response = client.post(API_URL, json=body)
        if response.status_code not in TRANSIENT_STATUSES:
            return response
    except httpx.TimeoutException:
        pass
    time.sleep(RETRY_DELAY_S)
    return client.post(API_URL, json=body)


def _error(error: dict[str, Any]) -> str:
    path = ".".join(str(part) for part in error.get("path") or [])
    kind = error.get("type") or "error"
    return f"{kind}{f' at {path}' if path else ''}: {error.get('message')}"


def fetch_merged_prs(
    repo: str,
    since: date,
    until: date,
    token: str,
    transport: httpx.BaseTransport | None = None,
) -> list[PRRecord]:
    """Every pull request of ``repo`` merged from ``since`` to ``until``, both days included.

    Raises ``ValueError`` when the window holds more than the search can return,
    ``httpx.HTTPError`` on an HTTP or network failure and ``RuntimeError`` on a GraphQL error
    or an answer without data, a cursor that does not move, a pull request without a merge
    commit, or fewer pull requests than the search counted: a partial list is never returned.
    """
    query = search_query(repo, since, until)
    records: dict[int, PRRecord] = {}  # by number: a page boundary can repeat a result
    cursor: str | None = None
    with httpx.Client(
        transport=transport,
        timeout=REQUEST_TIMEOUT_S,
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        while True:
            response = _post(client, {"query": QUERY, "variables": {"q": query, "cursor": cursor}})
            response.raise_for_status()
            payload = response.json()
            if payload.get("errors"):
                raise RuntimeError(f"GitHub GraphQL: {'; '.join(map(_error, payload['errors']))}")
            search = (payload.get("data") or {}).get("search")
            if not search:
                raise RuntimeError("GitHub GraphQL: no data in the answer")
            if search["issueCount"] > SEARCH_LIMIT:
                raise ValueError("narrow the window")
            for node in search["nodes"]:
                if node:
                    record = _record(node)
                    records[record.number] = record
            if not search["pageInfo"]["hasNextPage"]:
                break
            previous, cursor = cursor, search["pageInfo"]["endCursor"]
            if cursor is None or cursor == previous:
                raise RuntimeError("GitHub GraphQL: the cursor did not move")
    if len(records) < search["issueCount"]:
        raise RuntimeError(
            f"GitHub search returned {len(records)} of {search['issueCount']} pull requests"
        )
    return list(records.values())
