"""The text a pull request carries is untrusted: reading it must stay close to linear.

A backtracking pattern takes many seconds, or minutes, on these inputs; a linear one takes
well under a tenth of a second. The limit sits far from both so a slow runner passes.
"""

import time
from collections.abc import Callable
from functools import partial

import pytest

from tests.unit.hostile import INPUTS, SIZES
from tests.unit.prs import pr
from tryout.mine import authorship

LIMIT_S = 3.0

STEPS: dict[str, Callable[[str], object]] = {
    "comments": lambda text: authorship._without_comments(text),
    "template lines": lambda text: authorship._lines(text),
    "paragraphs": lambda text: authorship._paragraphs(text),
    "inline code": lambda text: authorship._without_code(text),
    "links": lambda text: authorship._LINK.sub(r"\1", text),
    "emphasis": lambda text: authorship._EMPHASIS.sub("", text),
    "trailers": lambda text: list(authorship._trailer_names(text)),
    "generator": lambda text: list(authorship._GENERATED.finditer(text)),
    "robot": lambda text: authorship._ROBOT.search(text),
    "statements": lambda text: list(authorship._STATEMENT.finditer(text)),
    "unticked box": lambda text: authorship._UNTICKED.match(text),
    "quote marker": lambda text: authorship._QUOTE.match(text),
    "negation": lambda text: authorship._NEGATION.search(text),
}


def _timed(call: Callable[[], object]) -> float:
    start = time.perf_counter()
    call()
    return time.perf_counter() - start


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("name", INPUTS)
def test_marking_hostile_text_is_fast(name: str, size: int) -> None:
    text = INPUTS[name](size)
    assert len(text) <= size
    hostile = pr(body=text, commit_messages=[text])
    assert _timed(lambda: authorship.ai_markers(hostile)) < LIMIT_S


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("name", INPUTS)
def test_each_step_is_fast_on_hostile_text(name: str, size: int) -> None:
    text = INPUTS[name](size)
    for step, run in STEPS.items():
        assert _timed(partial(run, text)) < LIMIT_S, step


# Unclosed fences make the rest of a message code, so those two inputs are left out.
@pytest.mark.parametrize("name", [n for n in INPUTS if not n.startswith("fence")])
def test_a_disclosure_after_hostile_text_is_still_found(name: str) -> None:
    text = INPUTS[name](SIZES[-1])
    disclosed = pr(body="", commit_messages=[text + "\n\nI used Claude."])
    assert "claude" in authorship.ai_markers(disclosed)
