"""The day's free allowance, shared by all runs of this computer."""

from __future__ import annotations

import errno
import json
import os
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tryout import config
from tryout.agents.opencode import LIMITS
from tryout.sandbox import allowance
from tryout.sandbox.allowance import NoRoom, book, left, settle

SMALL, LARGE = LIMITS["small"], LIMITS["large"]
NOON = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
LATE = datetime(2026, 12, 24, 23, 50, tzinfo=UTC)
NEXT = datetime(2026, 12, 25, 0, 10, tzinfo=UTC)
AFTER = datetime(2026, 12, 26, 0, 10, tzinfo=UTC)


@pytest.fixture(autouse=True)
def cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(config, "CACHE", tmp_path / "cache")
    return tmp_path / "cache"


def test_a_day_has_room_for_two_small_runs_or_a_large_one() -> None:
    assert allowance.neurons(SMALL.budget_input, SMALL.budget_output) == pytest.approx(4_998.6)
    assert allowance.neurons(LARGE.budget_input, LARGE.budget_output) == pytest.approx(9_706)
    book("a", SMALL, NOON)
    book("b", SMALL, NOON)
    with pytest.raises(NoRoom) as no_room:
        book("c", SMALL, NOON)
    assert no_room.value.reset_at == datetime(2026, 12, 25, tzinfo=UTC)
    assert left(NOON) == pytest.approx(2.8), "and the refused one took nothing"


def test_what_a_run_did_not_use_is_given_back() -> None:
    book("a", LARGE, NOON)
    with pytest.raises(NoRoom):
        book("b", SMALL, NOON)
    settle("a", 200_000, 10_000, NOON)
    assert left(NOON) == pytest.approx(10_000 - 1_100 - 364)
    book("b", SMALL, NOON)


def test_a_new_day_starts_afresh() -> None:
    book("a", LARGE, NOON)
    settle("a", LARGE.budget_input, LARGE.budget_output, NOON)
    assert left(NEXT) == 10_000


def test_a_run_over_midnight_counts_on_both_days() -> None:
    """How much of it the provider books to which day can't be told."""
    book("a", SMALL, LATE)
    assert left(NEXT) == pytest.approx(10_000 - 4_998.6), "it still runs"
    settle("a", 100_000, 0, NEXT)
    assert left(LATE) == left(NEXT) == pytest.approx(10_000 - 550)
    assert left(AFTER) == 10_000


def test_a_run_that_was_never_settled_keeps_its_place_for_a_day() -> None:
    """Its runner died, so what it used is not known."""
    book("a", SMALL, NOON)
    assert left(NOON) == left(NEXT) == pytest.approx(10_000 - 4_998.6)
    assert left(AFTER) == 10_000


def test_a_clock_that_was_wrong_for_a_while_loses_no_booking() -> None:
    """The next booking erased all that did not count on its day, and with the clock put right two
    more runs began on a day that was full."""
    book("a", SMALL, NOON)
    book("b", SMALL, NOON)
    book("c", SMALL, NOON + timedelta(days=2))
    assert left(NOON) == pytest.approx(2.8)
    with pytest.raises(NoRoom):
        book("d", SMALL, NOON)


def test_a_run_that_ends_on_a_day_before_its_start_counts_on_that_of_its_start() -> None:
    """Its clock was ahead when it began. It counted on no day at all."""
    book("a", SMALL, AFTER)
    settle("a", 100_000, 0, NOON)
    assert left(AFTER) == pytest.approx(10_000 - 550)


def test_a_booking_is_forgotten_a_week_after_its_last_day(cache: Path) -> None:
    def names() -> set[str]:
        return set(json.loads((cache / "allowance.json").read_text()))

    book("settled", SMALL, NOON)
    settle("settled", 1, 1, NOON)
    book("cut off", SMALL, NOON)  # counts on the next day too
    book("later", SMALL, NOON + timedelta(days=7))
    assert names() == {"settled", "cut off", "later"}
    book("b", SMALL, NOON + timedelta(days=8))
    assert names() == {"cut off", "later", "b"}
    book("c", SMALL, NOON + timedelta(days=9))
    assert names() == {"later", "b", "c"}


def test_two_runs_cannot_take_the_same_room() -> None:
    def try_to(run: int) -> bool:
        try:
            book(f"run-{run}", LARGE, NOON)
        except NoRoom:
            return False
        return True

    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(try_to, range(24))) == 1


def test_a_run_is_booked_and_settled_once() -> None:
    book("a", SMALL, NOON)
    with pytest.raises(ValueError):
        book("a", SMALL, NOON)
    settle("a", 1, 1, NOON)
    with pytest.raises(ValueError):
        settle("a", 1, 1, NOON)
    with pytest.raises(ValueError):
        settle("never-booked", 1, 1, NOON)


def test_a_booking_follows_what_is_known_about_the_run() -> None:
    with allowance.booked("a", SMALL) as use:
        assert left() == pytest.approx(10_000 - 4_998.6)
        use.unknown()
        use.tokens = 100_000, 0
    assert left() == pytest.approx(10_000 - 550)


def test_a_run_that_never_started_gives_everything_back() -> None:
    with pytest.raises(OSError), allowance.booked("a", SMALL):
        raise OSError("no containers today")
    assert left() == 10_000


@pytest.mark.parametrize("how", [OSError, KeyboardInterrupt])
def test_a_run_whose_use_is_not_known_keeps_its_booking(how: type[BaseException]) -> None:
    with pytest.raises(how), allowance.booked("a", SMALL) as use:
        use.unknown()
        raise how("the relay is gone")
    assert left() == pytest.approx(10_000 - 4_998.6)


@pytest.mark.parametrize(
    "damage",
    ["", "\0" * 99, "{", "[]", '{"a": 1}', '{"a": {"cost": "x"}}',
     '{"a": {"cost": 1e999, "start": "2026-12-24"}}'],
)  # fmt: skip
def test_a_damaged_ledger_starts_no_run(cache: Path, damage: str) -> None:
    book("a", SMALL, NOON)
    (cache / "allowance.json").write_text(damage)
    with pytest.raises(allowance.LedgerError, match=r"allowance\.json"):
        book("b", SMALL, NOON)
    assert (cache / "allowance.json").read_text() == damage, "and it is left for a person to see"


def test_a_damaged_ledger_says_when_it_can_go_on(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The day of the allowance ends at 00:00 UTC, whatever the clock on the wall says."""
    monkeypatch.setenv("TZ", "Asia/Kolkata")
    time.tzset()
    try:
        cache.mkdir()
        (cache / "allowance.json").write_text("")
        with pytest.raises(allowance.LedgerError) as told:
            left(NOON)
    finally:
        monkeypatch.undo()
        time.tzset()
    text = str(told.value)
    assert "Move the file away" in text and "after 00:05 UTC, which is 05:35 here" in text


def test_the_ledger_is_on_the_disk_before_it_takes_the_place_of_the_last_one(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without that, a loss of power can leave an empty file, and no run starts after it."""
    done: list[str] = []

    def noted(name: str) -> Any:
        real = getattr(os, name)

        def note(*args: Any) -> None:
            done.append(name)
            real(*args)

        return note

    for name in ("fsync", "replace"):
        monkeypatch.setattr(os, name, noted(name))
    assert left(NOON) == 10_000 and not (cache / "allowance.json").exists()
    book("a", SMALL, NOON)
    assert done == ["fsync", "replace"]
    left(NOON)
    assert done == ["fsync", "replace"], "to look changes nothing"


def test_a_ledger_that_cannot_be_written_stays_as_it_was(
    cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    book("a", SMALL, NOON)
    before = (cache / "allowance.json").read_bytes()

    def full(handle: int) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "fsync", full)
    with pytest.raises(OSError, match="No space left"):
        book("b", SMALL, NOON)
    assert (cache / "allowance.json").read_bytes() == before
    assert {path.name for path in cache.iterdir()} == {"allowance.json", "allowance.lock"}


def test_the_day_is_the_one_in_which_the_ledger_is_held(monkeypatch: pytest.MonkeyPatch) -> None:
    """A booking that waits for the ledger over midnight belongs to the new day. With the day
    before, it would take the bookings made since for old ones, and erase them."""
    clock = [LATE]

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return clock[0]

    def lock(file: object, how: int) -> None:
        clock[0] = NEXT  # another run had the ledger until after midnight
        real(file, how)

    real = allowance.fcntl.flock
    book("first", SMALL, NEXT)
    monkeypatch.setattr(allowance, "datetime", Clock)
    monkeypatch.setattr(allowance.fcntl, "flock", lock)
    book("second", SMALL)
    assert left(NEXT) == pytest.approx(10_000 - 2 * 4_998.6)


def test_a_run_is_settled_for_the_day_of_its_end_however_late_that_is_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On a full disk that may be days later, and none of them has to pay for it."""
    clock = [NOON]

    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return clock[0]

    def later(settles: Callable[[], None]) -> None:
        clock[0] = AFTER
        settles()

    monkeypatch.setattr(allowance, "datetime", Clock)
    with allowance.booked("a", SMALL, later) as use:
        use.tokens = 100_000, 0
    assert left(NOON) == pytest.approx(10_000 - 550)
    assert left(NEXT) == left(AFTER) == 10_000


def test_ctrl_c_settles_a_run_at_once_or_not_at_all(monkeypatch: pytest.MonkeyPatch) -> None:
    def waits(settles: Callable[[], None]) -> None:
        raise AssertionError("nobody waits for a disk any more")

    with pytest.raises(KeyboardInterrupt), allowance.booked("a", SMALL, waits) as use:
        use.tokens = 100_000, 0
        raise KeyboardInterrupt
    assert left() == pytest.approx(10_000 - 550)

    def full(*args: object) -> None:
        raise OSError(errno.ENOSPC, "no room")

    with pytest.raises(KeyboardInterrupt), allowance.booked("b", SMALL, waits) as use:
        use.tokens = 100_000, 0
        monkeypatch.setattr(allowance.store, "write_bytes_atomic", full)
        raise KeyboardInterrupt
    assert left() == pytest.approx(10_000 - 550 - 4_998.6), "it stays booked with all it may use"
