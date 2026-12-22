"""The names hidden tests need that the code does not have yet, for the note in the prompt."""

from __future__ import annotations

import re
from typing import Literal

MAX_NAMES = 20
_PYTHON = re.compile(r"cannot import name '(\w+)'|has no attribute '(\w+)'")
_TYPESCRIPT = re.compile(
    r"TS2305: Module .+ has no exported member '(\w+)'"
    r"|TS2724: .+ has no exported member named '(\w+)'"
    r"|TS2339: Property '(\w+)' does not exist"
)


def interface_names(
    language: Literal["python", "typescript"], output: str, typecheck_output: str | None
) -> list[str]:
    """The names that the tests' output before the fix, or the type checker's, says are missing:
    each once, in the order they are first seen, at most ``MAX_NAMES``."""
    pattern = _PYTHON if language == "python" else _TYPESCRIPT
    text = output + "\n" + (typecheck_output or "")
    names = [next(filter(None, match.groups())) for match in pattern.finditer(text)]
    return list(dict.fromkeys(names))[:MAX_NAMES]
