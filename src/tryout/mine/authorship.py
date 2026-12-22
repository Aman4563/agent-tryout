"""AI-authorship marks in a pull request's description and commit messages."""

from __future__ import annotations

import re

from tryout.mine.github import PRRecord

_AGENTS = "claude|copilot|cursor|codex|devin|grok|opencode|gemini|chatgpt|openai|anthropic"
# A co-author trailer, and an agent named on it.
_TRAILER_KEY = re.compile("co-authored-by:", re.IGNORECASE)
_AGENT = re.compile(_AGENTS, re.IGNORECASE)
# An agent credited as the generator: the whole word, and Cursor only with its capital.
_GENERATED = re.compile(
    rf"generated (?:with|by) [\[*_`]*((?-i:Cursor)|(?!cursor)(?:{_AGENTS}))(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_ROBOT = re.compile(r"🤖\s*generated", re.IGNORECASE)

# A first-person statement: "I used X", "we're using X", "I asked X". Only these words may stand
# between the subject and the verb. A noun or pronoun there means someone else did the using
# ("I saw someone using X"), and a negation is not among them.
_FILLER = (
    r"used\s+to|ended\s+up|ha(?:ve|s|d)\s+to"
    r"|to|able|chose|decided|managed|needed|successfully"
    r"|am|are|was|were|be|been|being|have|has|had|do|does|did"
    r"|will|would|can|could|may|might|must|should"
    r"|started|began|tried|kept|continued"
    r"|actually|additionally|afterwards|again|all|also|always|basically|both|briefly|currently"
    r"|definitely|even|extensively|first|frequently|further|heavily|however|indeed|initially"
    r"|instead|just|largely|later|lightly|mainly|mostly|now|occasionally|often|once|only"
    r"|originally|partially|partly|personally|previously|primarily|rarely|really|recently"
    r"|simply|sometimes|somewhat|sparingly|specifically|still|subsequently|then|too|twice|usually"
)
_TOOL = (
    r"(?>claude(?:\s+code)?|chatgpt|copilot|codex|gemini|opencode|grok|devin(?!['\u2019]s)"
    r"|(?-i:Cursor)|ai(?:\s+(?:tools?|assistants?))?|(?:large\s+)?language\s+models?|llms?)"
)
_STATEMENT = re.compile(
    r"\b(?:I|we)(?:['\u2019](?:ve|m|re|d))?\b"
    rf"(?:\s+(?:{_FILLER})){{0,3}}?"
    r"\s+(?P<verb>used|use|using|leveraged|relied\s+on|asked)"
    r"(?:\s+(?:a|an|the|some))?"
    r"(?:\s+(?:github|openai|anthropic|google))?"
    rf"\s+(?P<tool>{_TOOL})\b"
    r"(?![\s-]+(?:api|sdk|client|integration|extension|plugin|provider|support|position|movement)"
    r"s?\b)",
    re.IGNORECASE,
)

_UNTICKED = re.compile(r"[\s>]*(?:[-*+]|\d+[.)])\s*\[\s*\]")
_QUOTE = re.compile(r"\s*(?:>\s?)*")
# A backtick fence cannot have a backtick after it on its line; that is inline code.
_FENCE = re.compile(r"\s*(`{3,}(?=[^`]*$)|~{3,})")
_OWN_BLOCK = re.compile(r"\s*(?:(?:[-*+]|\d+[.)])\s|#|\|)")  # list item, heading, table row
_BACKTICKS = re.compile("`+")
# A Markdown link is read as its text. Neither part may hold its own opener, so a search from
# one opener stops at the next and the whole pass stays linear.
_LINK = re.compile(r"\[([^\[\]]*)\]\([^()]*\)")
_EMPHASIS = re.compile(r"(?<![A-Za-z0-9])[*_]+|[*_]+(?![A-Za-z0-9])")


# The text is written by strangers, so each step reads it in time close to linear. A pattern
# that scans ahead from every opener for a closer that may not exist does not.


def _without_comments(text: str) -> str:
    """``text`` without its HTML comments; a comment that is never closed stays."""
    kept, position = [], 0
    while (start := text.find("<!--", position)) >= 0:
        end = text.find("-->", start + 4)
        if end < 0:
            break
        kept.append(text[position:start])
        position = end + 3
    kept.append(text[position:])
    return "".join(kept)


def _without_code(text: str) -> str:
    """``text`` with each inline code span replaced by ``¤``.

    A span runs from a run of backticks to the next run of the same length. A run with no
    partner is plain text.
    """
    runs = [match.span() for match in _BACKTICKS.finditer(text)]
    partner: list[int | None] = [None] * len(runs)
    later: dict[int, int] = {}  # run length -> the nearest run of that length further on
    for index in range(len(runs) - 1, -1, -1):
        length = runs[index][1] - runs[index][0]
        partner[index] = later.get(length)
        later[length] = index
    kept, position, index = [], 0, 0
    while index < len(runs):
        closer = partner[index]
        if closer is None:
            index += 1
            continue
        kept.append(text[position : runs[index][0]])
        kept.append(" ¤ ")
        position = runs[closer][1]
        index = closer + 1
    kept.append(text[position:])
    return "".join(kept)


def _trailer_names(line: str) -> list[str]:
    """For each co-author trailer on ``line``, the first agent named after it."""
    names: list[str] = []
    position = 0
    while key := _TRAILER_KEY.search(line, position):
        agent = _AGENT.search(line, key.end())
        if agent is None:
            break
        names.append(agent[0].lower())
        position = agent.end()
    return names


def _lines(text: str) -> list[str]:
    """``text`` without what a template puts there: HTML comments and unticked boxes."""
    return [line for line in _without_comments(text).splitlines() if not _UNTICKED.match(line)]


def _quoted_lines(text: str) -> list[tuple[str, int, re.Match[str] | None]]:
    """Each line of ``text`` as (line without its quote marks, quote depth, fence mark)."""
    lines = []
    for raw in text.splitlines():
        quote = _QUOTE.match(raw)
        start = quote.end() if quote else 0
        line = raw[start:]
        lines.append((line, raw[:start].count(">"), _FENCE.match(line)))
    return lines


def _closed_fences(lines: list[tuple[str, int, re.Match[str] | None]]) -> set[int]:
    """The indexes of the lines whose fence mark has a closing fence further on.

    A closing fence has the same character, at least as many of them and nothing after them,
    in the same quote: a quote that ends first leaves the fence open. One pass backwards.
    """
    closed: set[int] = set()
    # For each quote depth still open, the longest closing fence further on, by character.
    later: list[tuple[int, dict[str, int]]] = []
    for index in range(len(lines) - 1, -1, -1):
        line, depth, mark = lines[index]
        while later and later[-1][0] > depth:
            later.pop()
        if mark is None:
            continue
        if not later or later[-1][0] != depth:
            later.append((depth, {}))
        longest = later[-1][1]
        char, length = mark[1][0], len(mark[1])
        if longest.get(char, 0) >= length:
            closed.add(index)
        if not line[mark.end() :].strip():
            longest[char] = max(length, longest.get(char, 0))
    return closed


def _paragraphs(text: str) -> list[str]:
    """The prose of ``text``, one string per paragraph, list item, heading or table row.

    HTML comments, fenced and inline code, emphasis marks and unticked boxes are left out.
    A fence that is never closed leaves out only its own mark, so a stray one hides nothing.
    Quoted text stays, and hard-wrapped lines are joined.
    """
    lines = _quoted_lines(_without_comments(text))
    closed = _closed_fences(lines)
    blocks: list[list[str]] = [[]]
    fence, fence_depth = "", 0
    depth = 0
    for index, (line, level, mark) in enumerate(lines):
        if fence:
            closes = mark is not None and level == fence_depth and mark[1].startswith(fence)
            if mark and closes and not line[mark.end() :].strip():
                fence = ""
            continue
        if mark:
            blocks.append([])
            if index in closed:
                fence, fence_depth = mark[1], level
                continue
            line = line[mark.end() :]
        if not line.strip() or _OWN_BLOCK.match(line) or level > depth:
            blocks.append([])
        depth = level
        if line.strip():
            blocks[-1].append(line.strip())
            if line.lstrip().startswith("#"):
                blocks.append([])
    joined = (" ".join(block) for block in blocks if block)
    return [
        _EMPHASIS.sub("", _LINK.sub(r"\1", _without_code(block)))
        for block in joined
        if not _UNTICKED.match(block)
    ]


def _tool_name(written: str) -> str:
    """``Claude Code`` as ``claude``, ``AI tools`` as ``ai``, ``language models`` as ``llm``."""
    words = written.lower().split()
    if words[-1].startswith(("llm", "model")):
        return "llm"
    return words[0]


def ai_markers(pr: PRRecord) -> list[str]:
    """The AI tools the pull request credits, lower case, each once.

    They are listed message by message (description first); within one, trailers and
    generator lines come before first-person statements. A ``🤖 Generated`` mark that names no
    known agent is reported as ``generated``.
    """
    found: dict[str, None] = {}
    for text in (pr.body, *pr.commit_messages):
        for line in _lines(text):
            names = _trailer_names(line) + [m[1].lower() for m in _GENERATED.finditer(line)]
            if not names and _ROBOT.search(line):
                names = ["generated"]
            found.update(dict.fromkeys(names))
        for paragraph in _paragraphs(text):
            for m in _STATEMENT.finditer(paragraph):
                name = _tool_name(m["tool"])
                if not (name == "devin" and m["verb"].lower() == "asked"):
                    found[name] = None
    return list(found)
