"""Merged pull requests from GitHub's GraphQL search.

Every string returned here (titles, bodies, comments, commit messages, paths) was written by
third parties. It is data: nothing in it is executed, interpolated into a query or followed.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

import httpx

from tryout.schema import Strict

API_URL = "https://api.github.com/graphql"
SEARCH_LIMIT = 1000  # GitHub's search returns at most this many results
REQUEST_TIMEOUT_S = 120.0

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
        commits(last: 30) { nodes { commit { message } } }
        closingIssuesReferences(first: 3) {
          nodes {
            number createdAt title body
            comments(first: 50) { nodes { author { login } createdAt body } }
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


class IssueRef(Strict):
    number: int
    created_at: datetime
    title: str
    body: str
    comments: list[Comment]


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
    commit_messages: list[str]  # the last 30 commits
    first_commit_at: datetime  # when the first commit was authored
    closing_issues: list[IssueRef]


def search_query(repo: str, since: date, until: date) -> str:
    return f"repo:{repo} is:pr is:merged merged:{since.isoformat()}..{until.isoformat()}"


def _nodes(connection: dict[str, Any] | None) -> list[dict[str, Any]]:
    return [node for node in (connection or {}).get("nodes") or [] if node]


def _login(author: dict[str, Any] | None) -> str:
    return str((author or {}).get("login") or "")


def _issue(node: dict[str, Any]) -> IssueRef:
    return IssueRef(
        number=node["number"],
        created_at=node["createdAt"],
        title=node["title"],
        body=node["body"] or "",
        comments=[
            Comment(
                author=_login(c["author"]) or "ghost",  # GitHub's name for a deleted account
                created_at=c["createdAt"],
                body=c["body"] or "",
            )
            for c in _nodes(node["comments"])
        ],
    )


def _record(node: dict[str, Any]) -> PRRecord:
    author = node["author"]
    login = _login(author)
    files = _nodes(node["files"])
    first = _nodes(node["firstCommit"])
    return PRRecord(
        number=node["number"],
        title=node["title"],
        author_login=login,
        author_is_bot=(author or {}).get("__typename") == "Bot" or login.endswith("[bot]"),
        created_at=node["createdAt"],
        merged_at=node["mergedAt"],
        merge_commit_sha=(node["mergeCommit"] or {}).get("oid") or "",
        body=node["body"] or "",
        labels=[label["name"] for label in _nodes(node["labels"])],
        files=[
            FileChange(path=f["path"], additions=f["additions"], deletions=f["deletions"])
            for f in files
        ],
        files_truncated=(node["files"] or {}).get("totalCount", 0) > len(files),
        commit_messages=[c["commit"]["message"] for c in _nodes(node["commits"])],
        # A pull request with no commits left has no files either, so no filter relies on this.
        first_commit_at=first[0]["commit"]["authoredDate"] if first else node["createdAt"],
        closing_issues=[_issue(i) for i in _nodes(node["closingIssuesReferences"])],
    )


def fetch_merged_prs(
    repo: str,
    since: date,
    until: date,
    token: str,
    transport: httpx.BaseTransport | None = None,
) -> list[PRRecord]:
    """Every pull request of ``repo`` merged from ``since`` to ``until``, both days included.

    Raises ``ValueError`` when the window holds more than the search can return,
    ``httpx.HTTPStatusError`` on an HTTP failure and ``RuntimeError`` on a GraphQL error: a
    partial list is never returned.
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
            response = client.post(
                API_URL, json={"query": QUERY, "variables": {"q": query, "cursor": cursor}}
            )
            response.raise_for_status()
            payload = response.json()
            if payload.get("errors"):
                messages = "; ".join(str(e.get("message")) for e in payload["errors"])
                raise RuntimeError(f"GitHub GraphQL: {messages}")
            search = payload["data"]["search"]
            if search["issueCount"] > SEARCH_LIMIT:
                raise ValueError("narrow the window")
            for node in search["nodes"]:
                if node:
                    record = _record(node)
                    records[record.number] = record
            if not search["pageInfo"]["hasNextPage"]:
                return list(records.values())
            cursor = search["pageInfo"]["endCursor"]
