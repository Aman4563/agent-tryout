"""Pull request text built to make a backtracking pattern slow."""

from __future__ import annotations

import sys
from collections.abc import Callable
from itertools import count


def _fill(unit: str, size: int) -> str:
    return (unit * (size // len(unit) + 1))[:size]


def _backtick_runs(size: int) -> str:
    """Runs of 1, 2, 3, ... backticks: no run has a partner of its own length."""
    parts, length = ["a"], 1
    for run in count(1):
        parts.append("`" * run + " b ")
        length += run + 3
        if length >= size:
            break
    return "".join(parts)[:size]


def _falling_backtick_runs(size: int) -> str:
    """The same runs, longest first, so a search for a partner reads to the end."""
    return "a" + _backtick_runs(size - 1)[:0:-1]


def _repeat(unit: str, prefix: str = "") -> Callable[[int], str]:
    return lambda size: prefix + _fill(unit, size - len(prefix))


INPUTS: dict[str, Callable[[int], str]] = {
    "backtick runs": _backtick_runs,
    "falling backtick runs": _falling_backtick_runs,
    "single backticks": _repeat("` a", "a "),
    "comment openers": _repeat("<!--"),
    "comment opener lines": _repeat("<!--\n"),
    "fences": _repeat("```"),
    "fence lines": _repeat("```\n~~~\n"),
    "unclosed fences": _repeat("```x\n"),
    "unclosed quoted fences": _repeat("> ```x\n> > ~~~y\n"),
    "subjects and fillers": _repeat("I have also then "),
    "contracted subjects": _repeat("we're "),
    "fences in list items": _repeat("- ```x\n"),
    "fences in nested quotes": _repeat("> ```x\n> > ```x\n> > > ```x\n"),
    "falling fence lengths": lambda size: "".join(
        "`" * length + "x\n" for length in range(int((2 * size) ** 0.5), 2, -1)
    )[:size],
    "falling fences then short lines": lambda size: (
        "".join("`" * length + "x\n" for length in range(int(size**0.5), 3, -1)) + "``x\n" * size
    )[:size],
    "punctuation": _repeat(". "),
    "symbols after a stop": _repeat("- ", "a. "),
    "unticked boxes": _repeat("- [ ] a\nb\n"),
    "deep quotes": _repeat(">"),
    "deep quote lines": lambda size: "".join(
        "> " * depth + "a\n" for depth in range(1, int(size**0.5))
    )[:size],
    "deep lists": _repeat("- "),
    "nested lists in a line": _repeat("+ "),
    "quotes and lists": _repeat("> - "),
    "deep list lines": lambda size: "".join(
        "  " * depth + "- a\n" for depth in range(int(size**0.5))
    )[:size],
    "images": _repeat("!["),
    "nested brackets": lambda size: "[" * (size // 2) + "]" * (size - size // 2),
    "link parens": _repeat("[a](("),
    "cdata openers": _repeat("<![CDATA[", "a "),
    "processing openers": _repeat("<?", "a "),
    "comment openers in a line": _repeat("<!--", "a "),
    "quoted attributes": _repeat('<a b="', "a "),
    "tables": _repeat("c|d\n", "a|b\n-|-\n"),
    "soft breaks": _repeat("a\n"),
    "tool chains": _repeat("Claude and ", "I used "),
    "sentence starts": _repeat("Used. "),
    "helped": _repeat("AI helped "),
    "trailers with names": _repeat("co-authored-by: Claude Martin <a@b.cd> "),
    "stars": _repeat("*"),
    "stars in a word": lambda size: "a" + "*" * (size - 2) + "a",
    "emphasis pairs": _repeat("a*_"),
    "subjects": _repeat("I "),
    "subjects and verbs": _repeat("I used a "),
    "space after a subject": lambda size: "I" + " " * (size - 2) + "x",
    "space after a verb": lambda size: "I used" + " " * (size - 7) + "x",
    "dashes after a tool": _repeat(" -", "I used AI"),
    "space only": _repeat(" \t"),
    "trailer keys": _repeat("co-authored-by:"),
    "generator credits": _repeat("generated with *"),
    "marks after a credit": _repeat("*", "generated with "),
    "space after a robot": _repeat(" ", "🤖"),
    "open brackets": _repeat("["),
    "open links": _repeat("[]("),
    "quote marks": _repeat("> "),
    "list digits": _repeat("9"),
    "space in a list item": _repeat(" ", "- "),
    "disclosure lines": _repeat("AI disclosure: "),
    "tool wrote": _repeat("Claude wrote the "),
    "tool was used": _repeat(". AI was used to "),
    "ticked boxes": _repeat("- [x] "),
    "ticked box lines": _repeat("> [x]\n"),
    "indented after an unclosed fence": _repeat("    a\n\n", "```\n\n"),
    "open tags": _repeat("<a ", "<div>\n"),
}
SIZES = (65_000, 130_000)

# A quote that is over after one line. The parser looks for its end up to the next blank line, so
# each unit makes it read the rest of the text again.
SHORT_QUOTES = {
    "fence": "x\n> ```\n",
    "fence alone": "> ```\nx\n",
    "closed fence": "x\n> ```\n> ```\n",
    "heading": "x\n> # a\n",
    "rule": "x\n> ---\n",
    "indented code": "x\n>     a\n",
    "tag": "x\n> <div>\n",
    "nested": "> x\n> > ```\n",
    "deep": "x\n> > > > # a\n",
}


def calls(run: Callable[[], object]) -> int:
    """How many functions ``run`` calls: a measure of its work that a busy machine does not
    change."""
    count = 0

    def note(frame: object, event: str, arg: object) -> None:
        nonlocal count
        count += event == "call"

    before = sys.getprofile()
    sys.setprofile(note)
    try:
        run()
    finally:
        sys.setprofile(before)
    return count
