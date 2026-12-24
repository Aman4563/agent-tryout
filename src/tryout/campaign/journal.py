"""What a campaign says while it runs: sentences for a person, and one line for each step in a
file that stays on this computer."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from tryout import config
from tryout.campaign import clock
from tryout.queue.db import Job
from tryout.secrets.redact import Redactor


@dataclass
class Journal:
    campaign: str
    say: Callable[[str], None]
    known: list[bytes] = field(default_factory=list, repr=False)  # what no line may hold

    @property
    def path(self) -> Path:
        return config.LOGS / f"{self.campaign}.jsonl"

    def step(self, step: str, detail: str = "", job: Job | None = None) -> None:
        line = {
            "ts": clock.now().isoformat(timespec="seconds"),
            "run_id": job.run_id if job else None,
            "lane": job.lane if job else None,
            "step": step,
            "detail": Redactor(self.known).redact_text(detail)[0],
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as log:
            log.write(json.dumps(line, ensure_ascii=False) + "\n")
