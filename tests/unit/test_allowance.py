"""The day's free allowance, shared by all runs of this computer."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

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


@pytest.mark.parametrize("damage", ["", "{", "[]", '{"a": 1}', '{"a": {"cost": "x"}}'])
def test_a_damaged_ledger_starts_no_run(cache: Path, damage: str) -> None:
    book("a", SMALL, NOON)
    (cache / "allowance.json").write_text(damage)
    with pytest.raises(allowance.LedgerError, match=r"allowance\.json"):
        book("b", SMALL, NOON)
    assert (cache / "allowance.json").read_text() == damage, "and it is left for a person to see"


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
