"""What a campaign says while it runs: sentences for a person, and one line for each step in a
file that stays on this computer."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from tryout import config
from tryout.campaign import clock
from tryout.queue.db import Job
from tryout.schema import RunRecord
from tryout.secrets.redact import Redactor


@dataclass
class Journal:
    campaign: str
    say: Callable[[str], None]
    lanes: dict[str, str]  # of each config id
    known: list[bytes] = field(default_factory=list, repr=False)  # what no line may hold

    @property
    def path(self) -> Path:
        return config.LOGS / f"{self.campaign}.jsonl"

    def clean(self, text: str) -> str:
        """The text without anything that looks like a secret."""
        return Redactor(self.known).redact_text(text)[0]

    def step(self, step: str, detail: str = "", of: Job | RunRecord | None = None) -> None:
        """Write a line. If the disk is full or the file gone there is none, and the work goes
        on."""
        line = {
            "ts": clock.now().isoformat(timespec="seconds"),
            "run_id": of.run_id if of else None,
            "lane": self.lanes.get(of.config_id) if of else None,
            "step": step,
            "detail": self.clean(detail),
        }
        with contextlib.suppress(OSError):
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as log:
                log.write(json.dumps(line, ensure_ascii=False) + "\n")
