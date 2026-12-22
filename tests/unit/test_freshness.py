from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from tryout.mine.freshness import Cutoff, freshness, load_cutoffs


def cutoff(match: str = "model-a", month: str = "2026-06") -> Cutoff:
    return Cutoff(
        match=match, cutoff=month, source="https://example.com", checked=date(2026, 12, 1)
    )


def test_freshness_boundary() -> None:
    cutoffs = [cutoff()]
    assert freshness(datetime(2026, 7, 1, tzinfo=UTC), "model-a-1", cutoffs) == "fresh"
    assert freshness(datetime(2026, 6, 30, 23, 59, tzinfo=UTC), "model-a-1", cutoffs) == "stale"
    assert freshness(datetime(2026, 7, 1, tzinfo=UTC), "model-b", cutoffs) == "unknown"
    assert freshness(datetime(2026, 7, 1, tzinfo=UTC), "x-model-a", cutoffs) == "unknown"


def test_december_ends_with_the_year() -> None:
    cutoffs = [cutoff(month="2025-12")]
    assert freshness(datetime(2025, 12, 31, tzinfo=UTC), "model-a", cutoffs) == "stale"
    assert freshness(datetime(2026, 1, 1, tzinfo=UTC), "model-a", cutoffs) == "fresh"


def test_the_month_ends_in_utc() -> None:
    east = timezone(timedelta(hours=9))
    assert freshness(datetime(2026, 7, 1, 8, tzinfo=east), "model-a", [cutoff()]) == "stale"


def test_a_time_without_a_zone_is_refused() -> None:
    for cutoffs in ([cutoff()], []):
        with pytest.raises(ValueError, match="time zone"):
            freshness(datetime(2026, 7, 1), "model-a", cutoffs)


def test_the_longest_prefix_wins() -> None:
    cutoffs = [cutoff("model"), cutoff("model-a", "2026-09"), cutoff("mod", "2020-01")]
    assert freshness(datetime(2026, 8, 1, tzinfo=UTC), "model-a-1", cutoffs) == "stale"
    assert freshness(datetime(2026, 8, 1, tzinfo=UTC), "model-b", cutoffs) == "fresh"


@pytest.mark.parametrize("month", ["2026-13", "2026-6", "2026", "2026-06-01", "2026-00"])
def test_a_cutoff_is_a_month(month: str) -> None:
    with pytest.raises(ValidationError):
        cutoff(month=month)


def test_an_empty_prefix_is_refused() -> None:
    with pytest.raises(ValidationError):
        cutoff(match="")


def test_the_committed_list_loads() -> None:
    assert load_cutoffs() == []
