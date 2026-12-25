"""The time for a campaign, in one place, so that a test can let days pass."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

# A timer stands still while the computer sleeps, so nobody waits longer than this at once before
# looking at the clock again.
STEP_S = 30.0


def now() -> datetime:
    return datetime.now(UTC)


def awake() -> float:
    """Seconds on a clock that stands still while the computer sleeps."""
    return time.monotonic()


_began: tuple[datetime, float] | None = None


@contextmanager
def watched() -> Iterator[None]:
    """``slept`` counts from the beginning of this block, and to its end."""
    global _began
    _began = now(), awake()
    try:
        yield
    finally:
        _began = None


def slept() -> timedelta:
    """How long the computer has slept while it was watched: the clock on the wall went on, and the
    other one stood still. A few seconds are only the first one being put right."""
    if _began is None:
        return timedelta()
    return max(timedelta(), now() - _began[0] - timedelta(seconds=awake() - _began[1]))


def sleep(seconds: float) -> None:
    time.sleep(seconds)


def wait_until(
    moment: datetime,
    meanwhile: Callable[[], None] = lambda: None,
    longest: timedelta = timedelta.max,
) -> bool:
    """``meanwhile`` is called after every step. False if it would take longer than ``longest``, as
    after the clock was put back."""
    while (left := moment - now()) > timedelta():
        if left > longest:
            return False
        sleep(min(left.total_seconds(), STEP_S))
        meanwhile()
    return True
