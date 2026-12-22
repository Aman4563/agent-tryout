"""Small faults in the lines a fix adds. Tests that notice none of them are weak."""

from __future__ import annotations

import ast
import io
import random
import re
import tokenize
from collections.abc import Iterator
from typing import Literal

from tryout.mine.split import parse_diff_files
from tryout.schema import MutantResult, Strict

Language = Literal["python", "typescript"]
_SUFFIXES: dict[Language, tuple[str, ...]] = {
    "python": (".py",),
    "typescript": (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"),
}
_HUNK = re.compile(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_IN_STRING = "s"  # stands in for each character of a string literal
_SWAPS = {
    "==": "!=", "!=": "==", "===": "!==", "!==": "===", "<": "<=", "<=": "<", ">": ">=",
    ">=": ">", "and": "or", "or": "and", "&&": "||", "||": "&&", "True": "False",
    "False": "True", "true": "false", "false": "true", "+": "-", "-": "+",
}  # fmt: skip
# Formatted code has a space on both sides of these, which sets a comparison apart from an
# arrow or a type argument, and a binary sign from a unary one.
_COMMON = {
    "equality": r"[=!]==?(?!=)",
    "less": r"(?<=\s)<=?(?=\s)",
    "greater": r"(?<=\s)>=?(?=\s)",
    "plus_minus": r"(?<=[\w)\]}]\s)[+-](?=\s)",
    "integer": r"(?<![\w.])\d+(?![\w.])",
}
_OPERATORS: dict[Language, dict[str, re.Pattern[str]]] = {
    "python": {
        name: re.compile(pattern)
        for name, pattern in {
            **_COMMON,
            "boolean_operator": r"\b(?:and|or)\b",
            "boolean": r"\b(?:True|False)\b",
            "return": r"(?<=\breturn )(?!None\s*$)\S.*",
        }.items()
    },
    "typescript": {
        name: re.compile(pattern)
        for name, pattern in {
            **_COMMON,
            "boolean_operator": r"&&|\|\|",
            "boolean": r"\b(?:true|false)\b",
            "return": r"(?<=^return )(?!undefined;?\s*$)\S.*|(?<=\sreturn )(?!undefined;?\s*$)\S.*",
        }.items()
    },
}


class Mutant(Strict):
    path: str
    line: int  # in the file after the fix, from 1
    before: str  # the whole line
    after: str
    op: str


def _added(text: str) -> Iterator[tuple[int, int, str]]:
    """Each added line of one file's diff: its index in the diff, its number in the new file."""
    number = 0
    for index, line in enumerate(text.split("\n")):
        if match := _HUNK.match(line):
            number = int(match[1])
        elif number and line.startswith("+"):
            yield index, number, line[1:]
            number += 1
        elif number and line.startswith(" "):
            number += 1


def _mask_line(line: str, comment: str) -> str:
    """``line`` with its strings masked and its comment blanked, judged by the line alone."""
    out, quote, index = [], "", 0
    while index < len(line):
        char = line[index]
        if quote:
            step = 2 if char == "\\" else 1
            out.append(_IN_STRING * len(line[index : index + step]))
            quote = "" if char == quote else quote
            index += step
            continue
        if line.startswith(comment, index):
            out.append(" " * (len(line) - index))
            break
        quote = char if char in "\"'`" else ""
        out.append(_IN_STRING if quote else char)
        index += 1
    return "".join(out)


def _mask_python(source: str) -> list[str]:
    """The lines of ``source`` with every string and comment masked, docstrings too."""
    lines = [list(line) for line in source.split("\n")]
    kinds = {
        tokenize.STRING: _IN_STRING,
        tokenize.FSTRING_START: _IN_STRING,
        tokenize.FSTRING_MIDDLE: _IN_STRING,
        tokenize.FSTRING_END: _IN_STRING,
        tokenize.COMMENT: " ",
    }
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type not in kinds:
            continue
        (first, start), (last, end) = token.start, token.end
        for row in range(first, last + 1):
            cells = lines[row - 1]
            left = start if row == first else 0
            right = end if row == last else len(cells)
            for column in range(left, min(right, len(cells))):
                cells[column] = kinds[token.type]
    return ["".join(line) for line in lines]


def _variants(line: str, masked: str, language: Language) -> Iterator[tuple[str, str]]:
    found = []
    for op, pattern in _OPERATORS[language].items():
        for match in pattern.finditer(masked):
            old = line[match.start() : match.end()]
            if op == "integer":
                new = str(int(old) + 1)
            elif op == "return":
                new = "None" if language == "python" else "undefined"
                if language == "typescript" and masked.count("{") != masked.count("}"):
                    continue
            else:
                new = _SWAPS[old]
            changed = line[: match.start()] + new + line[match.end() :]
            found.append((match.start(), op, changed))
    for _, op, changed in sorted(found):
        yield op, changed


def _parses(source: str, number: int, line: str) -> bool:
    lines = source.split("\n")
    lines[number - 1] = line
    try:
        ast.parse("\n".join(lines))
    except (SyntaxError, ValueError):
        return False
    return True


def make_mutants(
    code_patch: str,
    language: Language,
    seed: int,
    limit: int = 10,
    sources: dict[str, str] | None = None,
) -> list[Mutant]:
    """At most ``limit`` one-line faults in lines ``code_patch`` adds, drawn with ``seed``.

    ``sources`` holds the text of the files after the fix. With it, Python's own reader finds
    strings, docstrings and comments, which are left alone, and a fault that does not parse is
    never drawn. Without it, or in TypeScript, each line is judged by itself.
    """
    found: list[Mutant] = []
    for file in parse_diff_files(code_patch):
        if file.is_binary or not file.path.endswith(_SUFFIXES[language]):
            continue
        source = (sources or {}).get(file.path) if language == "python" else None
        masked = _mask_python(source) if source is not None else None
        for _, number, line in _added(file.text):
            hidden = (
                masked[number - 1]
                if masked is not None
                else _mask_line(line, "#" if language == "python" else "//")
            )
            for op, after in _variants(line, hidden, language):
                if source is None or _parses(source, number, after):
                    found.append(
                        Mutant(path=file.path, line=number, before=line, after=after, op=op)
                    )
    random.Random(seed).shuffle(found)  # noqa: S311 (a repeatable draw, no secret)
    return found[:limit]


def apply_mutant(code_patch: str, mutant: Mutant) -> str:
    """``code_patch`` with the fault in it, so that it still applies to the same base."""
    parts = []
    done = 0
    for file in parse_diff_files(code_patch):
        text = file.text
        if file.path == mutant.path:
            for index, number, line in _added(text):
                if number == mutant.line and line == mutant.before:
                    lines = text.split("\n")
                    lines[index] = "+" + mutant.after
                    text = "\n".join(lines)
                    done += 1
        parts.append(text)
    if done != 1:
        raise ValueError(f"{mutant.path}:{mutant.line} is not an added line of the patch")
    return "".join(parts)


def weak_tests(results: list[MutantResult]) -> bool | None:
    """True if no valid fault was caught, None if there was none to catch."""
    valid = [result for result in results if result.valid]
    return not any(result.caught for result in valid) if valid else None
