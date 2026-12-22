"""Whether a pull request was merged after a model's training data ends."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Literal

import yaml
from pydantic import Field

from tryout import config
from tryout.schema import Strict


class Cutoff(Strict):
    match: str = Field(min_length=1)  # the start of a model id
    cutoff: str = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")  # the last month, YYYY-MM
    source: str  # where the provider says so
    checked: date


def load_cutoffs() -> list[Cutoff]:
    text = (config.REPO_ROOT / "data" / "model_cutoffs.yaml").read_text(encoding="utf-8")
    return [Cutoff.model_validate(entry) for entry in yaml.safe_load(text) or []]


def freshness(
    merged_at: datetime, model_id: str, cutoffs: list[Cutoff]
) -> Literal["fresh", "stale", "unknown"]:
    """ "fresh" when ``merged_at`` is after the end of the model's cutoff month, in UTC.

    The entry with the longest matching start of ``model_id`` is used. A ``merged_at`` without
    a time zone raises ``ValueError``: it would be read in the zone of this machine.
    """
    if merged_at.utcoffset() is None:
        raise ValueError("merged_at has no time zone")
    known = max(
        (c for c in cutoffs if model_id.startswith(c.match)),
        key=lambda c: len(c.match),
        default=None,
    )
    if known is None:
        return "unknown"
    merged = merged_at.astimezone(UTC)
    return "fresh" if f"{merged:%Y-%m}" > known.cutoff else "stale"
