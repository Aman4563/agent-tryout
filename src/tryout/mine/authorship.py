"""AI-authorship marks in a pull request's description and commit messages."""

from __future__ import annotations

import re

from tryout.mine.github import PRRecord

_AGENTS = "claude|copilot|cursor|codex|devin|grok|opencode|gemini|chatgpt|openai|anthropic"
# The first agent named on a co-author trailer.
_TRAILER = re.compile(rf"co-authored-by:[^\n]*?({_AGENTS})", re.IGNORECASE)
# An agent credited as the generator: the whole word, and Cursor only with its capital.
_GENERATED = re.compile(
    rf"generated (?:with|by) [\[*_`]*((?-i:Cursor)|(?!cursor)(?:{_AGENTS}))(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_ROBOT = re.compile(r"🤖\s*generated", re.IGNORECASE)

# A first-person statement: "I used X", "we've been using X", "I asked X".
_TOOL = (
    r"(?>claude(?:\s+code)?|chatgpt|copilot|codex|gemini|opencode|grok|devin(?!['\u2019]s)"
    r"|(?-i:Cursor)|ai(?:\s+(?:tools?|assistants?))?|(?:large\s+)?language\s+models?|llms?)"
)
_STATEMENT = re.compile(
    r"\b(?:I|we)(?:['\u2019]ve)?\b"
    r"(?P<between>(?:\s+[\w'\u2019-]+){0,3}?)"
    r"\s+(?P<verb>used|use|using|leveraged|relied\s+on|asked)"
    r"(?:\s+(?:a|an|the|some))?"
    r"(?:\s+(?:github|openai|anthropic|google))?"
    rf"\s+(?P<tool>{_TOOL})\b"
    r"(?![\s-]+(?:api|sdk|client|integration|extension|plugin|provider|support|position|movement)"
    r"s?\b)",
    re.IGNORECASE,
)
_NEGATION = re.compile(
    r"\b(?:not|never|no|without|cannot|didnt|dont|havent)\b|n['\u2019]t\b", re.IGNORECASE
)

_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_UNTICKED = re.compile(r"[\s>]*(?:[-*+]|\d+[.)])\s*\[\s*\]")
_QUOTE = re.compile(r"\s*(?:>\s?)*")
_FENCE = re.compile(r"\s*(`{3,}|~{3,})")
_OWN_BLOCK = re.compile(r"\s*(?:(?:[-*+]|\d+[.)])\s|#|\|)")  # list item, heading, table row
_INLINE_CODE = re.compile(r"(`+)(?:(?!\1).)+?\1")
_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")  # a Markdown link is read as its text
_EMPHASIS = re.compile(r"(?<![A-Za-z0-9])[*_]+|[*_]+(?![A-Za-z0-9])")


def _lines(text: str) -> list[str]:
    """``text`` without what a template puts there: HTML comments and unticked boxes."""
    return [line for line in _HTML_COMMENT.sub("", text).splitlines() if not _UNTICKED.match(line)]


def _paragraphs(text: str) -> list[str]:
    """The prose of ``text``, one string per paragraph, list item, heading or table row.

    HTML comments, fenced and inline code, emphasis marks and unticked boxes are left out.
    Quoted text stays, and hard-wrapped lines are joined.
    """
    blocks: list[list[str]] = [[]]
    fence = ""
    depth = 0
    for raw in _HTML_COMMENT.sub("", text).splitlines():
        quote = _QUOTE.match(raw)
        start = quote.end() if quote else 0
        line, level = raw[start:], raw[:start].count(">")
        mark = _FENCE.match(line)
        if fence:
            if mark and mark[1].startswith(fence):
                fence = ""
            continue
        if mark:
            fence = mark[1]
            blocks.append([])
            continue
        if not line.strip() or _OWN_BLOCK.match(line) or level > depth:
            blocks.append([])
        depth = level
        if line.strip():
            blocks[-1].append(line.strip())
            if line.lstrip().startswith("#"):
                blocks.append([])
    joined = (" ".join(block) for block in blocks if block)
    return [
        _EMPHASIS.sub("", _LINK.sub(r"\1", _INLINE_CODE.sub(" ¤ ", block)))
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
            names = [m[1].lower() for p in (_TRAILER, _GENERATED) for m in p.finditer(line)]
            if not names and _ROBOT.search(line):
                names = ["generated"]
            found.update(dict.fromkeys(names))
        for paragraph in _paragraphs(text):
            for m in _STATEMENT.finditer(paragraph):
                if _NEGATION.search(m["between"]):
                    continue
                name = _tool_name(m["tool"])
                if not (name == "devin" and m["verb"].lower() == "asked"):
                    found[name] = None
    return list(found)
