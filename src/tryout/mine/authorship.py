"""AI-authorship marks in a pull request's description and commit messages."""

from __future__ import annotations

import re

from tryout.mine.github import PRRecord

_AGENTS = "claude|copilot|cursor|codex|devin|grok|opencode|gemini|chatgpt|openai|anthropic"
# The first agent named on a co-author trailer, and an agent credited as the generator.
_TRAILER = re.compile(rf"co-authored-by:[^\n]*?({_AGENTS})", re.IGNORECASE)
_GENERATED = re.compile(rf"generated (?:with|by) [\[*_`]*({_AGENTS})", re.IGNORECASE)
_ROBOT = re.compile(r"🤖\s*generated", re.IGNORECASE)
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_UNTICKED = re.compile(r"\s*(?:[-*+]|\d+[.)])\s*\[\s*\]")


def _lines(text: str) -> list[str]:
    """``text`` without what a template puts there: HTML comments and unticked boxes."""
    return [line for line in _HTML_COMMENT.sub("", text).splitlines() if not _UNTICKED.match(line)]


def ai_markers(pr: PRRecord) -> list[str]:
    """The agents the pull request credits, lower case, in first-seen order.

    A ``🤖 Generated`` mark that names no known agent is reported as ``generated``.
    """
    found: dict[str, None] = {}
    for text in (pr.body, *pr.commit_messages):
        for line in _lines(text):
            names = [m[1].lower() for p in (_TRAILER, _GENERATED) for m in p.finditer(line)]
            if not names and _ROBOT.search(line):
                names = ["generated"]
            found.update(dict.fromkeys(names))
    return list(found)
