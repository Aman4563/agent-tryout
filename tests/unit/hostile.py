"""Pull request text built to make a backtracking pattern slow."""

from __future__ import annotations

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
}
SIZES = (65_000, 130_000)
