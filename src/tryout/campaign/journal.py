"""What a campaign says while it runs: sentences for a person, and one line for each step in a
file that stays on this computer."""

from __future__ import annotations

import json
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from tryout import config
from tryout.campaign import clock
from tryout.queue.db import Job
from tryout.sandbox.collect import write_all
from tryout.schema import RunRecord
from tryout.secrets.redact import Redactor

_MOST_LATE = 1000  # lines that wait to be written: a disk may be full for weeks


@dataclass
class Journal:
    campaign: str
    say: Callable[[str], None]
    lanes: dict[str, str]  # of each config id
    known: list[bytes] = field(default_factory=list, repr=False)  # what no line may hold
    _late: deque[str] = field(default_factory=lambda: deque(maxlen=_MOST_LATE), repr=False)

    @property
    def path(self) -> Path:
        return config.LOGS / f"{self.campaign}.jsonl"

    def clean(self, text: str) -> str:
        """The text without anything that looks like a secret."""
        return Redactor(self.known).redact_text(text)[0]

    def step(self, step: str, detail: str = "", of: Job | RunRecord | None = None) -> None:
        """Write a line. If it can't be written, as on a full disk, the work goes on, and the line
        is written with the next one that can."""
        line = {
            "ts": clock.now().isoformat(timespec="seconds"),
            "run_id": of.run_id if of else None,
            "lane": self.lanes.get(of.config_id) if of else None,
            "step": step,
            "detail": self.clean(detail),
        }
        self._late.append(json.dumps(line, ensure_ascii=False) + "\n")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "ab", buffering=0) as log:
                before = log.tell()
                try:
                    write_all(log, "".join(self._late).encode("utf-8", "backslashreplace"))
                except OSError:
                    log.truncate(before)  # half a line would spoil the next one
                    raise
            self._late.clear()
        except OSError:
            pass
