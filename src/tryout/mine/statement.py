"""The task statement: the issue as it stood when the pull request was opened.

The text is written by strangers and is only cut, never followed. Every pattern here stops at
the next opening mark, so that reading stays close to linear on text built to be slow.
"""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Sequence
from datetime import datetime

from tryout.mine.github import IssueRef
from tryout.mine.split import added_lines

LINK_REMOVED = "[link removed]"
COMMIT_REMOVED = "[commit removed]"
DIFF_REMOVED = "[diff removed]"
MIN_LINE = 8  # characters an added line needs before it counts as a trace of the solution
MAX_SHARE = 0.5

# Everything a text file or a command argument cannot carry, line breaks and tabs apart.
_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff]")

_BRACKETED = r"\[(?:[^\[\]\\]|\\.|\[(?:[^\[\]\\]|\\.)*+\])*+\]"  # one level of brackets inside
_IN_PARENS = r"(?:[^()\n\\]|\\.|\([^()\n]*+\))*+"
_IMAGE = re.compile(
    rf"!{_BRACKETED}(?:\({_IN_PARENS}\)|\[[^\[\]\n]*+\])"
    r"""|<img\b(?:[^<>"']|"[^"<]*+"|'[^'<]*+')*+>|<img\b[^<>]*+>""",
    re.IGNORECASE | re.DOTALL,
)
_HASH = re.compile(r"(?<![0-9a-z_])[0-9a-f]{7,40}(?![0-9a-z_])", re.IGNORECASE)

_QUOTE = re.compile(r"(?: {0,3}> ?)*+")
_FENCE = re.compile(
    r"[ \t]*+(?:(?:[-*+]|\d{1,9}[.)])[ \t]++)*+"  # indented, or first in a list item
    r"(?:(`{3,})[ \t]*+([\w-]*+)[^`]*|(~{3,})[ \t]*+([\w-]*+).*)"
)
_CLOSING_FENCE = re.compile(r"[ \t]*+(`{3,}|~{3,})[ \t]*+")
_DIFF_INFO = frozenset({"diff", "patch", "udiff", "suggestion"})
_HUNK = re.compile(r"@@ -\d{1,9}(?:,(\d{1,9}))? \+\d{1,9}(?:,(\d{1,9}))? @@")
_DIFF_HEADERS = (
    "diff --git ", "index ", "--- ", "+++ ", "old mode ", "new mode ", "new file mode ",
    "deleted file mode ", "similarity index ", "dissimilarity index ", "rename from ",
    "rename to ", "copy from ", "copy to ", "Binary files ", "\\ No newline",
)  # fmt: skip


class StatementError(ValueError):
    """The statement cannot be told from what GitHub returned; ``reason`` goes to the log."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class _Lines:
    """The text line by line, with what is needed to find a fence's end without rereading."""

    def __init__(self, text: str) -> None:
        self.raw = text.split("\n")
        self.depth: list[int] = []
        self.bare: list[str] = []  # without the quote marks
        self.closes: list[tuple[str, int]] = []  # the mark and length of a closing fence
        for line in self.raw:
            quote = _QUOTE.match(line)
            end = quote.end() if quote else 0
            self.depth.append(line.count(">", 0, end))
            self.bare.append(line[end:])
            closing = _CLOSING_FENCE.fullmatch(line, end)
            self.closes.append((closing[1][0], len(closing[1])) if closing else ("", 0))
        # From each line to the end: the lowest quote depth and the longest closing fences.
        self.lowest = [0] * len(self.raw)
        self.longest: list[dict[str, int]] = [{}] * len(self.raw)
        lowest, longest = 1 << 60, {"`": 0, "~": 0}
        for at in range(len(self.raw) - 1, -1, -1):
            lowest = min(lowest, self.depth[at])
            mark, length = self.closes[at]
            if length > longest.get(mark, length):
                longest = {**longest, mark: length}
            self.lowest[at], self.longest[at] = lowest, longest

    def fence_end(self, start: int, mark: str) -> int | None:
        """The line after the fence opened on ``start``, or None if nothing closes it."""
        after = start + 1
        if after >= len(self.raw) or (
            self.lowest[after] >= self.depth[start] and self.longest[after][mark[0]] < len(mark)
        ):
            return None
        for at in range(after, len(self.raw)):
            if self.depth[at] < self.depth[start]:
                return at  # the quote it stood in is over
            if self.closes[at][0] == mark[0] and self.closes[at][1] >= len(mark):
                return at + 1
        return None

    def is_diff_start(self, at: int) -> bool:
        line = self.bare[at]
        return bool(
            line.startswith("diff --git ")
            or _HUNK.match(line)
            or (
                line.startswith("--- ")
                and at + 2 < len(self.bare)
                and self.bare[at + 1].startswith("+++ ")
                and _HUNK.match(self.bare[at + 2])
            )
        )

    def diff_end(self, at: int) -> int:
        """The line after the diff that starts on ``at``, by the line counts of its hunks."""
        while at < len(self.bare):
            hunk = _HUNK.match(self.bare[at])
            if not hunk:
                if not self.bare[at].startswith(_DIFF_HEADERS):
                    break
                at += 1
                continue
            old, new = (int(count or 1) for count in hunk.groups())
            at += 1
            while at < len(self.bare) and (old > 0 or new > 0):
                sign = self.bare[at][:1]
                if sign not in ("", " ", "+", "-", "\\"):
                    break
                old -= sign in ("", " ", "-")
                new -= sign in ("", " ", "+")
                at += 1
        return at


def _without_diffs(text: str) -> str:
    """``text`` with each pasted diff or suggested change replaced by a mark."""
    lines = _Lines(text)
    kept: list[str] = []
    at = 0
    while at < len(lines.raw):
        opening = _FENCE.fullmatch(lines.bare[at])
        end = None
        is_diff = False
        if opening:
            info = (opening[2] or opening[4] or "").lower()
            end = lines.fence_end(at, opening[1] or opening[3])
            is_diff = info in _DIFF_INFO
            if end is not None:
                is_diff = is_diff or any(
                    lines.bare[inner].startswith("diff --git ") or _HUNK.match(lines.bare[inner])
                    for inner in range(at + 1, end)
                )
            elif is_diff:  # never closed: take the lines that look like a diff, no more
                end = at + 1
                while end < len(lines.raw) and lines.bare[end][:1] in ("+", "-", " ", "@", "\\"):
                    end += 1
        elif lines.is_diff_start(at):
            is_diff, end = True, lines.diff_end(at)
            while not lines.bare[end - 1].strip():
                end -= 1  # blank lines at the end belong to the text
        end = at + 1 if end is None else end
        kept += [DIFF_REMOVED] if is_diff else lines.raw[at:end]
        at = end
    return "\n".join(kept)


def _fix_links(repo: str, pr: int) -> re.Pattern[str]:
    """Links to pull requests, commits and comparisons of ``repo`` or a fork of it with the
    same name, and every way to write a link to pull request ``pr``."""
    name = re.escape(repo.partition("/")[2])
    url = (
        r"(?<![\w.-])(?:https?://)?(?:(?:www|redirect|api|patch-diff)\.)?"
        r"github(?:usercontent)?\.com/(?:repos/|raw/)?"
        rf"(?:[\w.-]++/{name}/(?:pulls?|commits?|compare)/|{re.escape(repo)}/issues/{pr}(?!\d))"
        r"""[^\s()<>\[\]"'`|]*(?<![.,;:!?*])"""
    )
    return re.compile(
        rf"{_BRACKETED}\(\s*+<?{url}{_IN_PARENS}\)|<{url}>|{url}"
        rf"|(?<![\w&/#.-]){re.escape(repo)}#{pr}(?!\w)|(?<![\w&/#-])(?:GH-|#){pr}(?!\w)",
        re.IGNORECASE | re.DOTALL,
    )


def _title_at(issue: IssueRef, moment: datetime) -> str:
    """The title before the first change made at or after ``moment``, as GitHub recorded it."""
    later = [change for change in issue.title_changes if change.at >= moment]
    return min(later, key=lambda change: change.at).previous if later else issue.title


def title_was_changed(issue: IssueRef, pr_created_at: datetime) -> bool:
    """True when the statement's title is not the issue's title of today."""
    return _title_at(issue, pr_created_at) != issue.title


def build_statement(
    issue: IssueRef, pr_created_at: datetime, repo: str, pr: int, *, fix_shas: Sequence[str] = ()
) -> str:
    """The title, the body and the comments posted before the pull request was opened.

    Images go. Links to the fix, the ids of its commits (``fix_shas``) and pasted diffs are
    replaced by a mark. Raises ``StatementError`` when GitHub returned a part of the text only
    ("statement_cut_off"), does not say whether a comment is hidden
    ("comment_visibility_unknown"), or shows that the body or a comment used here was edited
    after the pull request was opened ("statement_edited"): what it said before is then not
    known here. Comments that a maintainer hid are left out.
    """
    comments = [c for c in issue.comments if c.created_at < pr_created_at]
    # Comments come oldest first, so one from after the opening shows that none is missing.
    if issue.title_changes_truncated or (
        issue.comments_truncated and len(comments) == len(issue.comments)
    ):
        raise StatementError("statement_cut_off", f"issue #{issue.number} was read in part")
    if any(c.hidden is None for c in comments):
        raise StatementError("comment_visibility_unknown", f"issue #{issue.number}")
    comments = [c for c in comments if not c.hidden]
    edits = [issue.body_edited_at, *(c.last_edited_at for c in comments)]
    if any(edit is not None and edit >= pr_created_at for edit in edits):
        raise StatementError("statement_edited", f"issue #{issue.number} was edited later")

    links = _fix_links(repo, pr)
    shas: dict[str, list[str]] = {}
    for sha in fix_shas:
        shas.setdefault(sha[:7], []).append(sha)

    def commit(match: re.Match[str]) -> str:
        found = match[0].lower()
        known = any(sha.startswith(found) for sha in shas.get(found[:7], []))
        return COMMIT_REMOVED if known else match[0]

    def clean(text: str) -> str:
        text = _CONTROLS.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
        text = _IMAGE.sub("", _without_diffs(text))
        return _HASH.sub(commit, links.sub(LINK_REMOVED, text))

    parts = [f"{clean(_title_at(issue, pr_created_at))}\n\n{clean(issue.body)}"]
    parts += [f"\n\n---\nComment by @{c.author}:\n{clean(c.body)}" for c in comments]
    return "".join(parts)


def _found(needles: set[str], text: str) -> set[str]:
    """The ``needles`` that occur anywhere in ``text``, in one pass over it (Aho-Corasick)."""
    starts = {text[at : at + MIN_LINE] for at in range(len(text) - MIN_LINE + 1)}
    needles = {n for n in needles if len(n) <= len(text) and n[:MIN_LINE] in starts}
    steps: list[dict[str, int]] = [{}]
    ends: dict[str, int] = {}
    for needle in needles:
        node = 0
        for char in needle:
            if char not in steps[node]:
                steps[node][char] = len(steps)
                steps.append({})
            node = steps[node][char]
        ends[needle] = node
    fallback = [0] * len(steps)  # the longest proper suffix that also starts a needle
    order: list[int] = []
    queue = deque(steps[0].values())
    while queue:
        node = queue.popleft()
        order.append(node)
        for char, child in steps[node].items():
            back = fallback[node]
            while back and char not in steps[back]:
                back = fallback[back]
            fallback[child] = steps[back].get(char, 0)
            queue.append(child)
    seen = [False] * len(steps)
    node = 0
    for char in text:
        while node and char not in steps[node]:
            node = fallback[node]
        node = steps[node].get(char, 0)
        seen[node] = True
    for node in reversed(order):
        if seen[node]:
            seen[fallback[node]] = True
    return {needle for needle, node in ends.items() if seen[node]}


def solution_in_statement(statement: str, code_patch: str) -> bool:
    """True when over half of the lines ``code_patch`` adds stand in the statement.

    A line counts from ``MIN_LINE`` characters on, spaces around it aside, if it holds a letter
    or a digit.
    """
    lines = [line.strip() for line in added_lines(code_patch)]
    lines = [line for line in lines if len(line) >= MIN_LINE and any(map(str.isalnum, line))]
    found = _found(set(lines), statement)
    return sum(line in found for line in lines) > MAX_SHARE * len(lines)
