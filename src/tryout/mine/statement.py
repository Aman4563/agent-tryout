"""The task statement: the issue as it stood when the pull request was opened.

The text is written by strangers and is only cut, never followed. Every pattern here stops at
the next opening mark, so that reading stays close to linear on text built to be slow.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from datetime import datetime
from functools import cached_property
from itertools import groupby

from tryout.mine.github import Comment, IssueRef
from tryout.mine.markdown import TooComplexError, code_blocks
from tryout.mine.split import added_lines

LINK_REMOVED = "[link removed]"
COMMIT_REMOVED = "[commit removed]"
DIFF_REMOVED = "[diff removed]"
MIN_LINE = 8  # characters an added line needs before it counts as a trace of the solution
MAX_SHARE = 0.5

# Everything a text file or a command argument cannot carry, line breaks and tabs apart.
_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff]")

# One level of brackets inside. An escaped bracket opens nothing.
_BRACKETED = r"\[(?:[^\[\]\\]|\\.|\[(?:[^\[\]\\]|\\.)*+\])*+\]"
_IN_PARENS = r"(?:[^()\n\\]|\\.|\([^()\n]*+\))*+"
_IMAGE = re.compile(
    rf"!{_BRACKETED}(?:\({_IN_PARENS}\)|\[[^\[\]\n]*+\])"
    r"""|<img\b(?:[^<>"']|"[^"<]*+"|'[^'<]*+')*+>|<img\b[^<>]*+>""",
    re.IGNORECASE | re.DOTALL,
)
_HASH = re.compile(r"(?<![0-9a-z])g?([0-9a-f]{7,40})(?![0-9a-z])", re.IGNORECASE)
_TICKS = re.compile(r"(\\*+)(`++)")
_BLANK = re.compile(r"\n[ \t>]*+(?=\n)")

_QUOTE = re.compile(r"[ \t]*+> ?")
# What can stand before the first line of a block: indents, quote marks and list marks.
_PREFIX = re.compile(r"(?:[ \t>]|(?:[-*+]|\d{1,9}[.)])(?=[ \t]))*+")
_FENCE = re.compile(r"(?:(`{3,})([^`]*+)|(~{3,})(.*+))")
_CLOSING_FENCE = re.compile(r"[ \t>]*+(`{3,}|~{3,})[ \t]*+")
_DIFF_INFO = frozenset({"diff", "patch", "udiff", "suggestion"})
_PRE = re.compile(r"(?<!`)<pre\b([^<>]*+)>(?:\s*+<code\b([^<>]*+)>)?", re.IGNORECASE)
_PRE_END = re.compile(r"</pre\s*+>", re.IGNORECASE)
_LANGUAGE = re.compile(
    r"""(?<![\w-])(?:lang|class)\s*+=\s*+(?:"([^"]*+)"|'([^']*+)'|([^\s"']++))""", re.IGNORECASE
)
_HUNK = re.compile(r"@@ -\d{1,9}(?:,(\d{1,9}))? \+\d{1,9}(?:,(\d{1,9}))? @@")
_LIST_ITEM = re.compile(r"[-+] {1,3}\S")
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


def _is_diff_language(name: str) -> bool:
    """ "diff" in any of the ways to write it: ".diff", "{.diff}", "diff-python"."""
    first = next(iter(name.strip("{} \t").split()), "")
    return not _DIFF_INFO.isdisjoint(re.split(r"[^a-z]+", first.lower()))


def _starts_diff(line: str) -> bool:
    return line.startswith("diff --git ") or _HUNK.match(line) is not None


class _Lines:
    """The text line by line. A diff can stand in quotes and lists, or be indented."""

    def __init__(self, text: str) -> None:
        self.raw = text.split("\n")

    def start(self, at: int) -> str:
        """Line ``at`` without what stands before a block."""
        line = self.raw[at]
        prefix = _PREFIX.match(line)
        return line[prefix.end() :] if prefix else line

    def place(self, at: int) -> tuple[int, int]:
        """How many quotes the block that starts on line ``at`` stands in, and its indent."""
        line = self.raw[at]
        prefix = line[: len(line) - len(self.start(at))]
        quotes = prefix.count(">")
        inner = prefix.rpartition(">")[2]
        return quotes, len((inner[1:] if quotes and inner[:1] == " " else inner).expandtabs(4))

    def inside(self, at: int, place: tuple[int, int]) -> tuple[str, bool]:
        """Line ``at`` without the quote marks and the indent of ``place``, and whether it had
        them all. A blank line has them."""
        quotes, indent = place
        line = self.raw[at]
        start = 0
        for _ in range(quotes):
            mark = _QUOTE.match(line, start)
            if not mark:
                break
            start, quotes = mark.end(), quotes - 1
        width = 0
        while width < indent and line[start : start + 1] in (" ", "\t"):
            width += 4 - width % 4 if line[start] == "\t" else 1
            start += 1
        rest = " " * (width - indent) + line[start:]
        return rest, not rest.strip() or (not quotes and width >= indent)

    def is_diff_start(self, at: int) -> bool:
        line = self.start(at)
        if _starts_diff(line):
            return True
        return (
            line.startswith("--- ")
            and at + 2 < len(self.raw)
            and self.start(at + 1).startswith("+++ ")
            and _HUNK.match(self.start(at + 2)) is not None
        )

    def diff_end(self, at: int) -> int:
        """The line after the diff that starts on ``at``.

        The line counts of its hunks tell. Lines with a mark that follow are taken too, as the
        counts are not always right.
        """
        place = self.place(at)
        line = self.start(at)
        end = at
        while True:
            hunk = _HUNK.match(line)
            end += 1
            if hunk:
                end = self._marked(self._hunk_end(end, place, *hunk.groups()), place)
            if end >= len(self.raw):
                return end
            line = self.inside(end, place)[0].lstrip()
            if not _HUNK.match(line) and not line.startswith(_DIFF_HEADERS):
                return end

    def _hunk_end(self, at: int, place: tuple[int, int], *counts: str | None) -> int:
        old, new = (int(count or 1) for count in counts)
        while at < len(self.raw) and (old > 0 or new > 0):
            line, _ = self.inside(at, place)
            sign = line[:1]
            if sign not in ("", " ", "+", "-", "\\"):
                if not self.raw[at][:1].isspace():
                    break
                sign = " "  # indented less than the first line
            old -= sign in ("", " ", "-")
            new -= sign in ("", " ", "+")
            at += 1
        return at

    def _marked(self, at: int, place: tuple[int, int]) -> int:
        """The line after the added and removed lines from ``at`` on. After a blank line, what
        reads as a list item is text."""
        end = at
        while at < len(self.raw):
            line, is_inside = self.inside(at, place)
            if line.strip():
                after_blank = at > end
                if not is_inside or line[0] not in "+-" or (after_blank and _LIST_ITEM.match(line)):
                    break
                end = at + 1
            at += 1
        return end

    def fence_end(self, at: int, mark: str) -> int | None:
        """The line after the fence opened on line ``at``, or None when nothing closes it
        before the quote it stands in ends."""
        at_lines, lengths, longer = self._fences.closing.get(
            (mark[0], self._fences.depth[at]), ([], [], [])
        )
        # Each step passes a longer mark that is still too short, so a walk is no longer than
        # the opening mark itself.
        found = bisect_right(at_lines, at)
        while found < len(at_lines) and lengths[found] < len(mark):
            found = longer[found]
        if found < len(at_lines) and at_lines[found] < self._fences.quote_end[at]:
            return at_lines[found] + 1
        return None

    def holds_diff_start(self, start: int, end: int) -> bool:
        return self._fences.next_diff[start] < end

    def holds_diff_fence(self, start: int, end: int) -> bool:
        return self._fences.next_diff_fence[start] < end

    @cached_property
    def _fences(self) -> _Fences:
        return _Fences(self)

    def diff_fence_end(self, at: int, mark: str) -> int:
        """The line after a diff fence that the parser did not see as one.

        Its closing fence ends it. That fence can belong to a later block with text in between;
        only when this is plain is the text kept.
        """
        end = self.fence_end(at, mark)
        marked = self._marked_end(at, len(self.raw) if end is None else end)
        if end is None:
            return marked
        return marked if self._is_text_and_fence(at, marked, end) else end

    def _marked_end(self, at: int, stop: int) -> int:
        """The line after the lines from ``at`` + 1 on that look like a diff, up to ``stop``."""
        place = self.place(at)
        at += 1
        while at < stop:
            if self.inside(at, place)[0][:1] not in ("", "+", "-", " ", "@", "\\"):
                return at
            at += 1
        return at

    def _is_text_and_fence(self, at: int, start: int, end: int) -> bool:
        """True when the lines from ``start`` on, after the marked ones of the diff fence on
        ``at``, are text that starts after a blank line or with a tag, hold no line with a diff
        mark, and lead to a fence that names its language."""
        place = self.place(at)
        if (
            not any(self.inside(line, place)[0][:1] in ("+", "-") for line in range(at + 1, start))
            or start >= end
            or not (self.start(start).startswith("<") or not self.start(start - 1).strip())
        ):
            return False
        for line in range(start, end):
            opening = _FENCE.fullmatch(self.start(line))
            if opening and (opening[2] or opening[4] or "").strip():
                return True
            if opening or self.start(line)[:1] in ("+", "-", "@"):
                return False
        return False


class _Fences:
    """For each line of a text: where its quote ends, the closing fences that follow, and the
    next line that starts a diff or opens a diff fence. Read once, so that no search rereads."""

    def __init__(self, lines: _Lines) -> None:
        count = len(lines.raw)
        self.depth = [lines.place(at)[0] for at in range(count)]
        self.quote_end = [count] * count  # the next line in fewer quotes
        waiting: list[int] = []
        for at, depth in enumerate(self.depth):
            while waiting and self.depth[waiting[-1]] > depth:
                self.quote_end[waiting.pop()] = at
            waiting.append(at)
        # By mark and quotes: the lines, the lengths, and the index of the next longer one.
        self.closing: dict[tuple[str, int], tuple[list[int], list[int], list[int]]] = {}
        for at, line in enumerate(lines.raw):
            if closing := _CLOSING_FENCE.fullmatch(line):
                key = closing[1][0], self.depth[at]
                found, lengths, _ = self.closing.setdefault(key, ([], [], []))
                found.append(at)
                lengths.append(len(closing[1]))
        for _, lengths, longer in self.closing.values():
            longer += [len(lengths)] * len(lengths)
            open_: list[int] = []
            for index, length in enumerate(lengths):
                while open_ and lengths[open_[-1]] < length:
                    longer[open_.pop()] = index
                open_.append(index)
        self.next_diff = [count] * (count + 1)
        self.next_diff_fence = [count] * (count + 1)
        for at in range(count - 1, -1, -1):
            line = lines.start(at)
            opening = _FENCE.fullmatch(line)
            is_fence = opening and _is_diff_language(opening[2] or opening[4] or "")
            self.next_diff[at] = at if _starts_diff(line) else self.next_diff[at + 1]
            self.next_diff_fence[at] = at if is_fence else self.next_diff_fence[at + 1]


def _without_pre_diffs(text: str) -> str:
    """``text`` with each diff in an HTML ``<pre>`` replaced by a mark."""
    kept: list[str] = []
    at = 0
    while opening := _PRE.search(text, at):
        closing = _PRE_END.search(text, opening.end())
        if not closing:
            break
        names = (
            name
            for attributes in opening.groups("")
            for found in _LANGUAGE.finditer(attributes)
            for name in "".join(found.groups("")).split()
        )
        content = text[opening.end() : closing.start()]
        if any(map(_is_diff_language, names)) or any(
            _starts_diff(line.lstrip(" \t>")) for line in content.split("\n")
        ):
            # Quote and list marks before the tag go with it.
            line = text.rfind("\n", at, opening.start()) + 1 or at
            prefix = _PREFIX.fullmatch(text, line, opening.start())
            kept += [text[at : line if prefix else opening.start()], DIFF_REMOVED]
        else:
            kept.append(text[at : closing.end()])
        at = closing.end()
    kept.append(text[at:])
    return "".join(kept)


def _blocks(text: str) -> Iterator[tuple[str, bool]]:
    """``text`` in parts of whole lines, each with whether it is a code sample. A pasted diff
    or suggested change is replaced by a mark."""
    lines = _Lines(text)
    samples = {start: (end, info) for start, end, info in code_blocks(text)}
    at = code_until = 0
    while at < len(lines.raw):
        stop, info = samples.get(at, (at, None))
        code_until = max(code_until, stop)
        opening = _FENCE.fullmatch(lines.start(at))
        mark = (opening[1] or opening[3]) if opening else ""
        whole = stop if info is not None else at + 1  # what is kept or removed at once
        end = None
        if info is not None:
            if _is_diff_language(info) or lines.holds_diff_start(at + 1, stop):
                end = stop
            elif (len(mark) == 3 or not info.strip()) and lines.holds_diff_fence(at + 1, stop):
                # This can be the end of a block that the parser did not see: read each line.
                whole = at + 1
        elif opening and _is_diff_language(opening[2] or opening[4] or ""):
            end = lines.diff_fence_end(at, mark)
        elif mark and (closed := lines.fence_end(at, mark)) is not None:
            # In an HTML block, for one, where the parser sees no code.
            if not lines.holds_diff_fence(at + 1, closed):
                if lines.holds_diff_start(at + 1, closed):
                    end = closed
                else:
                    whole = closed
        elif lines.is_diff_start(at):
            end = lines.diff_end(at)
        if end is not None:
            place = lines.place(at)
            while end > at + 1 and not lines.inside(end - 1, place)[0].strip():
                end -= 1  # blank lines at the end belong to the text
            yield DIFF_REMOVED, False
        else:
            end = whole
            yield "\n".join(lines.raw[at:end]), at < code_until
        at = end


def _code_spans(text: str) -> list[tuple[int, int]]:
    """Where the code between backticks stands in ``text``, which holds no code block."""
    spans: list[tuple[int, int]] = []
    start = 0
    for end in [*(blank.start() for blank in _BLANK.finditer(text)), len(text)]:
        marks = list(_TICKS.finditer(text, start, end))
        start = end
        following: dict[int, list[int]] = {}
        for at in range(len(marks) - 1, -1, -1):
            following.setdefault(len(marks[at][2]), []).append(at)
        at = 0
        while at < len(marks):
            # An escaped backtick opens nothing; inside code a backslash is plain text.
            escaped = len(marks[at][1]) % 2
            same = following.get(len(marks[at][2]) - escaped, [])
            while same and same[-1] <= at:
                same.pop()
            if same:  # a span ends at the next mark of the same length
                spans.append((marks[at].start(2) + escaped, marks[same[-1]].end()))
                at = same[-1]
            at += 1
    return spans


def _without_images(text: str) -> str:
    """``text``, which holds no code block, without the images outside code spans."""
    spans = _code_spans(text)
    kept: list[str] = []
    at = passed = 0
    while image := _IMAGE.search(text, at):
        while passed < len(spans) and spans[passed][1] <= image.start():
            passed += 1
        if passed < len(spans) and spans[passed][0] <= image.start():
            end = spans[passed][1]
            kept.append(text[at:end])
        else:
            end = image.end()
            kept.append(text[at : image.start()])
        at = end
    kept.append(text[at:])
    return "".join(kept)


def _without_diffs_and_images(text: str) -> str:
    groups = groupby(_blocks(_without_pre_diffs(text)), key=lambda block: block[1])
    parts = [("\n".join(part for part, _ in group), is_code) for is_code, group in groups]
    return "\n".join(part if is_code else _without_images(part) for part, is_code in parts)


def _fix_links(repo: str, pr: int) -> re.Pattern[str]:
    """Links to any pull request, commit or comparison of ``repo`` or of a fork of it with the
    same name, and every way to write a link to pull request ``pr``."""
    own = re.escape(repo)
    name = re.escape(repo.partition("/")[2])
    # To the end of the address; a stop is a part of it only when more follows.
    more = r"""[^\s()<>\[\]"'`|.,;:!?*]"""
    tail = rf"(?:{more}|[.,;:!?*]++(?={more}))*+"
    page = r"(?:pulls?/\d|commits?/[0-9a-f]|compare/)"
    issue = rf"issues/{pr}(?!\d)"
    url = (
        r"(?<![\w.-])(?:https?://)?(?:(?:www|redirect|api|patch-diff)\.)?"
        r"github(?:(?:usercontent)?\.com|\.dev)(?::\d{1,5})?/++(?:repos/|raw/)?"
        rf"(?:[\w.-]++/{name}/(?:pulls?|commits?|compare)/|{own}/{issue}){tail}"
    )
    # Without a host: from the page of an issue, or from the root of the site.
    relative = (
        rf"(?:(?:\.{{1,2}}/)*+(?:{page}|{issue})|(?:\.{{1,2}}/)*+/?[\w.-]++/{name}/{page}"
        rf"|/{own}/{issue}){tail}"
    )
    bare = rf"(?<![\w&/#.:-])/?{own}/{page}{tail}"
    branch = rf"(?<![\w&/#.-])(?:refs/)?(?:pull|pulls)/{pr}(?:/(?:head|merge))?(?![\w/])"
    return re.compile(
        rf"(?<!\\){_BRACKETED}\(\s*+<?(?:{url}|{relative}){_IN_PARENS}\)|<{url}>|{url}|{bare}"
        rf"""|(?:(?<=\]: )|(?<=href=["'])){relative}|{branch}"""
        rf"|(?<![\w&/#.-]){own}#{pr}(?!\w)"
        rf"|(?<![^\W_])(?<![&/#-])(?:(?:PR|pull request)[ -]?#?|GH-|#){pr}(?![^\W_])",
        re.IGNORECASE | re.DOTALL,
    )


def _title_at(issue: IssueRef, moment: datetime) -> str:
    """The title before the first change made at or after ``moment``, as GitHub recorded it."""
    later = [change for change in issue.title_changes if change.at >= moment]
    return min(later, key=lambda change: change.at).previous if later else issue.title


def title_was_changed(issue: IssueRef, pr_created_at: datetime) -> bool:
    """True when the statement's title is not the issue's title of today."""
    return _title_at(issue, pr_created_at) != issue.title


def _statement(
    issue: IssueRef, comments: list[Comment], title: str, clean: Callable[[str], str]
) -> str:
    parts = [f"{clean(title)}\n\n{clean(issue.body)}"]
    parts += [f"\n\n---\nComment by @{c.author}:\n{clean(c.body)}" for c in comments]
    return "".join(parts)


def build_statement(
    issue: IssueRef, pr_created_at: datetime, repo: str, pr: int, *, fix_shas: Sequence[str] = ()
) -> str:
    """The title, the body and the comments posted before the pull request was opened.

    Images go. Links to the fix, the ids of its commits (``fix_shas``) and pasted diffs are
    replaced by a mark. Raises ``StatementError`` when GitHub returned a part of the text only
    ("statement_cut_off"), does not say whether a comment is hidden
    ("comment_visibility_unknown"), or shows that the body or a comment used here was edited
    after the pull request was opened ("statement_edited"): what it said before is then not
    known here. A text that would take too long to read raises "statement_too_complex".
    Comments that a maintainer hid are left out.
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
        found = match[1].lower()
        known = any(sha.startswith(found) for sha in shas.get(found[:7], []))
        return COMMIT_REMOVED if known else match[0]

    def clean(text: str) -> str:
        text = _CONTROLS.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
        text = _without_diffs_and_images(text)
        return _HASH.sub(commit, links.sub(LINK_REMOVED, text))

    try:
        return _statement(issue, comments, _title_at(issue, pr_created_at), clean)
    except TooComplexError as error:
        raise StatementError("statement_too_complex", f"issue #{issue.number}: {error}") from None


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
