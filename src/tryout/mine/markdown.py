"""Markdown as GitHub shows it, read with a CommonMark parser.

The text is untrusted, so the parse has to stay close to linear and must not drop anything a
reader would see. Three rules are changed for that, or to follow what GitHub shows:

- a fence with no closing fence is not a code block: its mark goes and the text is read,
  indented lines too;
- past ``MAX_DEPTH`` quote and list marks are plain text, where the parser would skip the rest;
- ``<!--`` with no ``-->`` after it opens nothing.

One cost stays: to find where a quote ends, the parser reads up to the next blank line, also when
the quote is over long before. The lines it reads in vain are counted, and past ``MAX_REREAD`` of
them the text is refused with ``TooComplexError``.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from markdown_it import MarkdownIt
from markdown_it.ruler import RuleOptionsType
from markdown_it.rules_block import StateBlock, blockquote, fence
from markdown_it.token import Token

MAX_DEPTH = 16  # nested quote and list levels
MAX_REREAD = 20_000  # lines read past the end of a quote, in all quotes of a text
_FENCE = re.compile(r"`{3,}|~{3,}")
_QUOTE = re.compile(r"(?: {0,3}> ?)*")
_UNTICKED = re.compile(r"\[\s*\](?=\s|\Z)")
_TAG = re.compile(r"<(?=[A-Za-z/!?])[^<>]*>")
_HTML_MARKS = re.compile(r"(?<![A-Za-z0-9])[*_`]+|[*_`]+(?![A-Za-z0-9])")


class TooComplexError(ValueError):
    """The text would take the parser too long: its quotes end again and again after a line."""


@dataclass(frozen=True)
class Passage:
    """One paragraph, heading, table cell or block of code."""

    shown: str  # the text a reader sees, its lines kept
    prose: str | None  # the same with code spans masked; None for a code block


@dataclass(frozen=True)
class _Searched:
    """Lines ``start`` to ``stop`` of one container, searched for closing fences in vain."""

    start: int
    stop: int
    lines: list[int]  # the lines that could close a fence
    longest: list[int]  # the longest mark from each of those lines to ``stop``


def _paragraph(state: StateBlock, start: int, text: str) -> None:
    opening = state.push("paragraph_open", "p", 1)
    opening.map = [start, start + 1]
    inline = state.push("inline", "", 0)
    inline.content = text
    inline.map = [start, start + 1]
    inline.children = []
    state.push("paragraph_close", "p", -1)


def _unclosed_until(state: StateBlock, start: int, end: int, mark: str) -> int | None:
    """``None`` if the fence opened on line ``start`` is closed inside its container, else
    the line where the container stops.

    A search that fails has read the whole container, so the closing fences it passed are
    remembered and no later opener there reads those lines again.
    """
    searched: dict[tuple[int, int, int, str], _Searched]
    searched = state.env.setdefault("searched_fences", {})
    key = (state.level, state.blkIndent, end, mark[0])
    known = searched.get(key)
    if known and known.start <= start < known.stop:
        after = bisect_right(known.lines, start)
        closed = after < len(known.lines) and known.longest[after] >= len(mark)
        return None if closed else known.stop
    closers: list[tuple[int, int]] = []
    line = start
    while (line := line + 1) < end:
        position = state.bMarks[line] + state.tShift[line]
        maximum = state.eMarks[line]
        if position < maximum and state.sCount[line] < state.blkIndent:
            break  # the container ended
        if position >= maximum or state.src[position] != mark[0] or state.is_code_block(line):
            continue
        stop = state.skipCharsStr(position, mark[0])
        if state.skipSpaces(stop) >= maximum:
            if stop - position >= len(mark):
                return None
            closers.append((line, stop - position))
    longest, best = [], 0
    for _, length in reversed(closers):
        best = max(best, length)
        longest.append(best)
    searched[key] = _Searched(start, line, [at for at, _ in closers], longest[::-1])
    return line


def _fence(state: StateBlock, start: int, end: int, silent: bool) -> bool:
    if state.is_code_block(start):
        return False
    position = state.bMarks[start] + state.tShift[start]
    maximum = state.eMarks[start]
    opening = _FENCE.match(state.src, position, maximum)
    if not opening:
        return False
    rest = state.src[opening.end() : maximum]
    if opening[0][0] == "`" and "`" in rest:
        return False
    stop = _unclosed_until(state, start, end, opening[0])
    if stop is None:
        return fence(state, start, end, silent)
    if not silent:
        state.env["unclosed_until"] = max(stop, state.env.get("unclosed_until", 0))
        if rest.strip():
            _paragraph(state, start, rest.strip())
        state.line = start + 1
    return True


def _after_unclosed(state: StateBlock, start: int, end: int, silent: bool) -> bool:
    """Indented lines that an unclosed fence holds are text, not an indented code block."""
    stop = min(end, state.env.get("unclosed_until", 0))
    if silent or start >= stop or not state.is_code_block(start):
        return False
    lines = []
    line = start
    while line < stop and not state.isEmpty(line) and state.is_code_block(line):
        lines.append(state.src[state.bMarks[line] + state.tShift[line] : state.eMarks[line]])
        line += 1
    _paragraph(state, start, "\n".join(lines))
    state.line = line
    return True


def _quote(state: StateBlock, start: int, end: int, silent: bool) -> bool:
    """The parser's own rule, with a count of the lines it looked at past the quote's end."""
    if silent:
        return blockquote(state, start, end, silent)
    looked: list[int] = state.env.setdefault("quotes_looked_to", [])
    looked.append(0)  # set by the first rule that reads the inside of the quote
    is_quote = blockquote(state, start, end, silent)
    reread = looked.pop() - state.line
    if is_quote and reread > 0:
        state.env["reread"] = state.env.get("reread", 0) + reread
    if state.env.get("reread", 0) > MAX_REREAD:
        raise TooComplexError(f"over {MAX_REREAD} lines were read past the end of a quote")
    return is_quote


def _inside_quote(state: StateBlock, start: int, end: int, silent: bool) -> bool:
    """Notes how far the quote just opened was looked for; never a block itself."""
    looked = state.env.get("quotes_looked_to")
    if looked and not looked[-1]:
        looked[-1] = end
    return False


def _too_deep(state: StateBlock, start: int, end: int, silent: bool) -> bool:
    # Indented lines too: under a flattened list they would otherwise read as code.
    if silent or state.level < MAX_DEPTH:
        return False
    _paragraph(state, start, state.src[state.bMarks[start] : state.eMarks[start]].strip())
    state.line = start + 1
    return True


def _parser() -> MarkdownIt:
    parser = MarkdownIt("commonmark", {"maxNesting": MAX_DEPTH + 4}).enable("table")
    ends: RuleOptionsType = {"alt": ["paragraph", "reference", "blockquote", "list"]}
    parser.block.ruler.at("fence", _fence, ends)
    quote_ends: RuleOptionsType = {"alt": ["paragraph", "reference", "blockquote", "list"]}
    parser.block.ruler.at("blockquote", _quote, quote_ends)
    parser.block.ruler.before("table", "too_deep", _too_deep)
    parser.block.ruler.before("too_deep", "inside_quote", _inside_quote)
    parser.block.ruler.before("code", "after_unclosed", _after_unclosed)
    return parser


_PARSER = _parser()


def _without_unclosed_openers(text: str) -> str:
    """``text`` without the ``<!--`` marks that no ``-->`` follows."""
    cut = max(text.rfind("-->") - 1, 0)
    return text[:cut] + text[cut:].replace("<!--", "")


def _without_comments(text: str) -> str:
    """``text`` without its comments; ``<!-->`` is a whole one, as in CommonMark."""
    kept, position = [], 0
    while (start := text.find("<!--", position)) >= 0:
        end = text.find("-->", start + 2)
        if end < 0:
            break
        kept.append(text[position:start])
        position = end + 3
    kept.append(text[position:])
    return "".join(kept)


def _inline(children: list[Token], is_name: Callable[[str], bool]) -> Passage:
    shown: list[str] = []
    prose: list[str] = []
    for token in children:
        if token.type in ("softbreak", "hardbreak"):
            piece = "\n"
        elif token.type in ("link_open", "link_close") and token.markup == "autolink":
            piece = "<" if token.nesting == 1 else ">"  # an address on a trailer
        elif token.type in ("text", "image", "code_inline"):
            piece = token.content
        else:
            continue  # emphasis, links, HTML tags and comments show no text of their own
        shown.append(piece)
        masked = token.type == "code_inline" and not is_name(piece.strip())
        prose.append(" ¤ " if masked else piece)
    return Passage("".join(shown), "".join(prose))


def _label_lines(source: list[str], inline: Token) -> int:
    """How many lines of an unticked box's paragraph are its label.

    GitHub shows a following line that is not indented under the box as text of its own.
    """
    lines = inline.content.split("\n")
    start = inline.map[0] if inline.map else 0
    for offset in range(1, len(lines)):
        line = source[start + offset]
        quote = _QUOTE.match(line)
        if not line[quote.end() if quote else 0 :].startswith((" ", "\t")):
            return offset
    return len(lines)


def code_blocks(text: str) -> list[tuple[int, int, str | None]]:
    """The blocks of code in ``text``, with ``\n`` line ends: the first line, the line
    after the last, and what the fence says after its mark, or None for an indented block."""
    tokens: list[Token] = []
    _PARSER.block.parse(_without_unclosed_openers(text), _PARSER, {}, tokens)
    return [
        (token.map[0], token.map[1], token.info if token.type == "fence" else None)
        for token in tokens
        if token.type in ("fence", "code_block") and token.map
    ]


def read(text: str, is_name: Callable[[str], bool]) -> list[Passage]:
    """The passages of ``text``. HTML comments and unticked boxes are left out.

    ``is_name`` says whether a code span holds a name that must stay readable in the prose.
    """
    text = _without_unclosed_openers(text.replace("\r\n", "\n").replace("\r", "\n"))
    source = text.split("\n")
    environment: dict[str, Any] = {}
    tokens = _PARSER.parse(text, environment)
    passages: list[Passage] = []
    for index, token in enumerate(tokens):
        if token.type in ("fence", "code_block"):
            passages.append(Passage(token.content, None))
        elif token.type == "html_block":
            seen = _TAG.sub("", _without_comments(token.content))
            seen = _HTML_MARKS.sub("", seen)
            passages.append(Passage(seen, seen))
        elif token.type == "inline":
            children = token.children or []
            item = index >= 2 and tokens[index - 2].type == "list_item_open"
            if item and _UNTICKED.match(token.content):
                rest = token.content.split("\n")[_label_lines(source, token) :]
                parsed = _PARSER.parseInline("\n".join(rest), environment)
                children = parsed[0].children or []
            passages.append(_inline(children, is_name))
    return passages
