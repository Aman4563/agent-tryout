"""The time for a campaign, in one place, so that a test can let days pass."""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import UTC, datetime

# A timer stands still while the computer sleeps, so nobody waits longer than this at once before
# looking at the clock again.
STEP_S = 30.0


def now() -> datetime:
    return datetime.now(UTC)


def awake() -> float:
    """Seconds on a clock that stands still while the computer sleeps."""
    return time.monotonic()


def sleep(seconds: float) -> None:
    time.sleep(seconds)


def wait_until(moment: datetime, meanwhile: Callable[[], None] = lambda: None) -> None:
    """``meanwhile`` is called after every step."""
    while (left := (moment - now()).total_seconds()) > 0:
        sleep(min(left, STEP_S))
        meanwhile()
