"""The provider's free allowance for a day, shared by every run on this computer.

A run books the whole cost of its budget before it starts and is settled with what it used. So
the runs of a day can't use more than the day's allowance together, even if one of them dies on
the way: its booking then stands. The provider counts for itself and has the last word; this
only keeps a run from starting that would be cut off in the middle.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta

from pydantic import Field, TypeAdapter, ValidationError

from tryout import config, store
from tryout.schema import Strict, TokenLimits

# https://developers.cloudflare.com/workers-ai/platform/pricing/, read 2026-12-24. The day ends
# at 00:00 UTC. A paid plan goes on from there and bills, which nothing here can see.
NEURONS_A_DAY = 10_000
NEURONS_PER_INPUT_TOKEN, NEURONS_PER_OUTPUT_TOKEN = 5_500 / 1e6, 36_400 / 1e6  # GLM-4.7-Flash


# A booking is kept for so long after its last day. A clock that was wrong for a while and is put
# right makes a day count again that seemed to be over.
_KEPT = timedelta(days=7)


class NoRoom(Exception):
    """A run does not fit in what is left of the day."""

    def __init__(self, reset_at: datetime) -> None:
        super().__init__(f"the free allowance has no room for this run until {reset_at:%F %R} UTC")
        self.reset_at = reset_at


class LedgerError(RuntimeError):
    """The ledger can't be read, so nobody knows what is left."""


class _Booking(Strict):
    cost: float = Field(ge=0, allow_inf_nan=False)
    start: date
    end: date | None = None  # None: it still runs, or its runner died

    @property
    def last(self) -> date:
        return self.end or self.start + timedelta(days=1)

    def counts_on(self, day: date) -> bool:
        """A run over midnight counts on both days: which part fell on which is not known."""
        return self.start <= day <= self.last


_BOOKINGS = TypeAdapter(dict[str, _Booking])


def neurons(input_tokens: int, output_tokens: int) -> float:
    return input_tokens * NEURONS_PER_INPUT_TOKEN + output_tokens * NEURONS_PER_OUTPUT_TOKEN


def next_reset(now: datetime) -> datetime:
    tomorrow = now.astimezone(UTC).date() + timedelta(days=1)
    return datetime.combine(tomorrow, time(), UTC)


def _written(found: dict[str, _Booking]) -> bytes:
    return json.dumps(_BOOKINGS.dump_python(found, mode="json"), indent=1).encode() + b"\n"


@contextmanager
def _bookings() -> Iterator[dict[str, _Booking]]:
    """The bookings, held alone. What the block changes in them is on the disk when it ends without
    an error, whatever happens to the computer after that."""
    path = config.CACHE / "allowance.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            found = _BOOKINGS.validate_json(path.read_bytes()) if path.exists() else {}
        except ValidationError:
            again = next_reset(datetime.now(UTC)) + timedelta(minutes=5)
            raise LedgerError(
                f"{path} is damaged, so nobody knows what is left of the day's free allowance. "
                "Move the file away. If a run has used the allowance today, start again only "
                f"after 00:05 UTC, which is {again.astimezone():%H:%M} here."
            ) from None
        before = _written(found)
        yield found
        if (after := _written(found)) != before:
            store.write_bytes_atomic(path, after)


def _day(now: datetime | None) -> date:
    return (now or datetime.now(UTC)).astimezone(UTC).date()


def _left(found: dict[str, _Booking], day: date) -> float:
    return NEURONS_A_DAY - sum(b.cost for b in found.values() if b.counts_on(day))


def left(now: datetime | None = None) -> float:
    """What no run has booked or used today, in neurons."""
    with _bookings() as found:
        return _left(found, _day(now))


def book(run_id: str, limits: TokenLimits, now: datetime | None = None) -> None:
    """Take the cost of a run's whole budget from the day, or raise NoRoom."""
    cost = neurons(limits.budget_input, limits.budget_output)
    with _bookings() as found:
        # Read once the ledger is held: the day may have turned while waiting for it.
        now = now or datetime.now(UTC)
        day = _day(now)
        if run_id in found:
            raise ValueError(f"{run_id} is booked already")
        if cost > _left(found, day):
            raise NoRoom(next_reset(now))
        for old in [key for key, booking in found.items() if day > booking.last + _KEPT]:
            del found[old]
        found[run_id] = _Booking(cost=cost, start=day)


class Use:
    """What is known about the tokens a run used: none, until its agent starts."""

    tokens: tuple[int, int] | None = (0, 0)

    def unknown(self) -> None:
        """From here on only the relay's log can tell."""
        self.tokens = None


def _at_once(do: Callable[[], None]) -> None:
    do()


@contextmanager
def booked(
    run_id: str, limits: TokenLimits, patiently: Callable[[Callable[[], None]], None] = _at_once
) -> Iterator[Use]:
    """Book a run for the block, and settle it by what is known at the end. If that is nothing,
    the booking stands. ``patiently`` does the settling, and may do it again until it works:
    otherwise a full disk would cost the day a whole budget."""
    book(run_id, limits)
    use, stopped = Use(), False
    try:
        yield use
    except KeyboardInterrupt:
        stopped = True
        raise
    finally:
        tokens, ended = use.tokens, datetime.now(UTC)
        if tokens is not None and not stopped:
            patiently(lambda: settle(run_id, *tokens, now=ended))
        elif tokens is not None:  # nobody waits for anything any more
            with contextlib.suppress(OSError):
                settle(run_id, *tokens, now=ended)


def settle(run_id: str, input_tokens: int, output_tokens: int, now: datetime | None = None) -> None:
    """Put what a run used in the place of its booking. By a clock that was put back in the middle
    of the run it ends before it began. Then it counts on the day of its start."""
    with _bookings() as found:
        if run_id not in found or found[run_id].end is not None:
            raise ValueError(f"{run_id} is not booked")
        cost, start = neurons(input_tokens, output_tokens), found[run_id].start
        found[run_id] = _Booking(cost=cost, start=start, end=max(start, _day(now)))
