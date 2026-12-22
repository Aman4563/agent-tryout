"""The text a pull request carries is untrusted: reading it must stay close to linear.

A backtracking pattern, or a parser rule that rescans from every opener, takes tens of seconds
or minutes on these inputs; a linear one takes at most a few, on the densest brackets. Times
are this thread's CPU time, so a busy machine does not count.
"""

import time
from collections.abc import Callable
from functools import partial

import pytest

from tests.unit.hostile import INPUTS, SIZES
from tests.unit.prs import pr
from tryout.mine import authorship, markdown

LIMIT_S = 10.0
FLOOR_S = 0.5  # keeps the growth check quiet where both times are tiny

STEPS: dict[str, Callable[[str], object]] = {
    "reading": lambda text: markdown.read(text, authorship.is_tool_name),
    "trailers": lambda text: list(authorship._trailer_names(text)),
    "generator": lambda text: list(authorship._GENERATED.finditer(text)),
    "robot": lambda text: authorship._ROBOT.search(text),
    "statements": lambda text: list(authorship._statements(text)),
}


def _timed(call: Callable[[], object]) -> float:
    start = time.thread_time()
    call()
    return time.thread_time() - start


@pytest.mark.parametrize("name", INPUTS)
def test_marking_hostile_text_is_fast_and_grows_linearly(name: str) -> None:
    took = []
    for size in SIZES:
        text = INPUTS[name](size)
        assert len(text) <= size
        hostile = pr(body=text, commit_messages=[text])
        took.append(_timed(partial(authorship.ai_markers, hostile)))
    small, large = took
    assert large < LIMIT_S
    # Twice the text: about twice the time if linear, four times if quadratic.
    assert large < 3 * small + FLOOR_S, f"{small:.2f} s, then {large:.2f} s"


@pytest.mark.parametrize("name", INPUTS)
def test_each_step_is_fast_on_hostile_text(name: str) -> None:
    text = INPUTS[name](SIZES[-1])
    for step, run in STEPS.items():
        assert _timed(partial(run, text)) < LIMIT_S, step


@pytest.mark.parametrize("name", INPUTS)
def test_a_disclosure_after_hostile_text_is_still_found(name: str) -> None:
    text = INPUTS[name](SIZES[-1])
    disclosed = pr(body="", commit_messages=[text + "\n\nI used Claude."])
    assert "claude" in authorship.ai_markers(disclosed)
