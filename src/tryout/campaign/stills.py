"""When the campaign stood still, and why.

It is kept in a file beside the queue, so that ``status`` and the page of the day can say it while
the runner waits, and also when it is gone. What lasts for more than ten minutes is told on the
screen too, once for each reason until a run is made again. Room on the disk can come and go with
every run, so that is told twice a day at most.

Nothing here raises. A campaign goes on if this cannot be written, as on a full disk, and the owner
is told all the same. It is kept in memory then, and written as soon as it can be. A file that is
lost costs a notice that comes twice."""

from __future__ import annotations

import contextlib
import json
import os
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from pydantic import Field

from tryout import config, store
from tryout.campaign import clock, machine, words
from tryout.schema import Strict

NEWS = timedelta(minutes=10)  # what lasts longer is told
_BLOCK = 4096  # what a file takes of the disk at least


class Still(Strict):
    reason: str
    todo: str = ""  # what the owner can do, or that there is nothing to do
    since: datetime
    until: datetime | None = None  # when it goes on, if that is known
    ended: datetime | None = None
    over: bool = False  # the runner itself has ended

    def is_long(self) -> bool:
        return (self.ended or clock.now()) - self.since > NEWS

    def days(self) -> list[date]:
        """The days that it fell on, by the clock of UTC."""
        first, last = day_of(self.since), day_of(self.ended or clock.now())
        return [first + timedelta(days=n) for n in range((last - first).days + 1)]


class Kept(Strict):
    stills: list[Still] = Field(default_factory=list)
    told: list[str] = Field(default_factory=list)  # the reasons that were told since the last run
    running: bool = False  # a runner has begun and has not said that it ends


def day_of(moment: datetime) -> date:
    return moment.astimezone(UTC).date()


def _path(campaign: str) -> Path:
    return config.QUEUE_DIR / f"{campaign}.stills.json"


def look(campaign: str) -> Kept:
    """What there is. Nothing, if the file is missing or damaged."""
    try:
        return Kept.model_validate_json(_path(campaign).read_bytes())
    except (OSError, ValueError):
        return Kept()


def _write(campaign: str, kept: Kept) -> None:
    """With spaces behind it, for what comes later. Without a free byte nothing new gets on the
    disk, but what a file has can be written over, so ``status`` can say what the runner waits for.
    """
    path, data = _path(campaign), kept.model_dump_json(indent=1).encode()
    size = (len(data) // _BLOCK + 2) * _BLOCK
    try:
        store.write_bytes_atomic(path, data.ljust(size))
    except OSError:
        with open(path, "r+b", buffering=0) as file:
            size = os.fstat(file.fileno()).st_size
            if len(data) > size:
                raise
            file.write(data.ljust(size))


def last_sign(campaign: str) -> datetime | None:
    """When a runner last showed that it was alive: by a step in its log, or while it waited."""
    signs = []
    with contextlib.suppress(OSError):
        signs.append(datetime.fromtimestamp(_path(campaign).stat().st_mtime, UTC))
    with contextlib.suppress(OSError, ValueError, IndexError, KeyError):
        log = (config.LOGS / f"{campaign}.jsonl").read_bytes().splitlines()
        signs.append(datetime.fromisoformat(json.loads(log[-1])["ts"]))
    return max(signs, default=None)


class Stills:
    """What the one runner of a campaign writes down of it."""

    def __init__(
        self, campaign: str, clean: Callable[[str], str], page: Callable[[date], None]
    ) -> None:
        self.campaign = campaign
        self._clean = clean  # of secrets
        self._page = page  # writes the page of a day anew
        self._kept = Kept()
        self._saved: bool | None = None  # None: the file is not ours yet
        # Since when nothing was done and nothing told, whatever the reasons were.
        self._idle: datetime | None = None
        self._day = day_of(clock.now())

    # --- A runner ---

    def read(self) -> None:
        """There is one runner, and it is this one, so the file is its own from now on. It may have
        stood still already."""
        mine, self._kept, self._saved = self._kept, look(self.campaign), True
        self._kept.stills += mine.stills
        self._kept.told += mine.told

    def start(self) -> None:
        """What the last runner stood still for is over. One that was cut off could not say so."""
        now = clock.now()
        sign = min(last_sign(self.campaign) or now, now)
        for last in [still for still in self._kept.stills if still.ended is None]:
            self._close(last, now if last.over else sign)
        if self._kept.running:
            self.add(words.GONE, sign, now)
        self._kept.running = True
        self._save()

    def stop(self, reason: str, todo: str = "", *, notice: bool = True) -> None:
        """The runner ends, and there is something left to do."""
        self.end()
        now = clock.now()
        reason, todo = self._clean(reason), self._clean(todo)
        still = Still(reason=reason, todo=todo, since=now, over=True)
        self._kept.stills.append(still)
        self._kept.running = False
        if notice:
            machine.notify(words.has_stopped(reason, todo))
        self._save()
        self._page(day_of(now))

    def finish(self) -> None:
        self.end()
        self._kept.running = False
        self._save()

    # --- A standstill ---

    def begin(
        self,
        reason: str,
        todo: str = "",
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        quiet: bool = False,
    ) -> None:
        """The campaign stands still from now on, or still does. ``since``: it began earlier.
        ``quiet``: somebody else tells it."""
        now, last = clock.now(), self._last()
        if last is None or not self._goes_on(last, reason, since, now):
            self.end()
            last = Still(reason=reason, since=since or now)
            self._kept.stills.append(last)
        last.todo, last.until, last.ended = self._clean(todo), until, None
        if quiet:
            self._idle = None
        elif self._idle is None and reason not in self._kept.told:
            self._idle = now
        self._save()

    @staticmethod
    def _goes_on(last: Still, reason: str, since: datetime | None, now: datetime) -> bool:
        """Whether it is the same one, which was over for a moment or with one try."""
        if last.over or last.reason != reason:
            return False
        return last.ended is None or last.since == since or now - last.ended < NEWS

    def tick(self) -> None:
        """Half a minute has passed. Tell it if it has lasted for long."""
        now, last = clock.now(), self._last()
        if self._saved is False:
            self._save()
        if last is None or last.ended is not None or (last.until and now >= last.until):
            return
        self._sign()
        often = last.reason in words.ROOM and self._today(last.reason) >= 2
        news = last.reason not in self._kept.told and not often
        if news and self._idle is not None and now - self._idle > NEWS:
            last.since = min(last.since, self._idle)
            self._idle = None
            machine.notify(words.stands_still(last.reason, last.todo, last.since))
            self._kept.told.append(last.reason)
            self._save()
            self._page(day_of(now))
        if self._day != day_of(now):
            self._page(self._day)
            self._day = day_of(now)
            self._page(self._day)

    def end(self, at: datetime | None = None) -> None:
        """It goes on, or stands still for another reason from now on."""
        last = self._last()
        if last is not None and last.ended is None:
            self._close(last, at or clock.now())
            self._save()

    def progress(self) -> None:
        """A run was made or graded, so whatever comes now is new."""
        self._idle = None
        if self._kept.told:
            self._kept.told = []
            self._save()

    def slept(self, how: timedelta, since: datetime) -> None:
        """The computer has slept for this long, some time since then."""
        if how <= NEWS:
            return
        self.add(words.slept(how), since, clock.now())
        machine.notify(words.on_waking_up(how))

    def add(self, reason: str, since: datetime, ended: datetime) -> None:
        """One that is over already."""
        still = Still(reason=reason, since=since, ended=ended)
        self._kept.stills.append(still)
        self._close(still, ended)
        self._save()

    # ---

    def _today(self, reason: str) -> int:
        """How often it has stood still for that on this day, for long and before this time."""
        today, before = day_of(clock.now()), self._kept.stills[:-1]
        return sum(still.reason == reason and today in still.days() for still in before)

    def _last(self) -> Still | None:
        return self._kept.stills[-1] if self._kept.stills else None

    def _close(self, still: Still, at: datetime) -> None:
        still.ended = max(still.since, at)
        if not still.is_long():
            self._kept.stills.remove(still)
            return
        self._save()  # the pages read it
        for day in still.days():
            self._page(day)

    def _save(self) -> None:
        if self._saved is None:
            return
        self._saved = False
        with contextlib.suppress(OSError):
            _write(self.campaign, self._kept)
            self._saved = True
        self._sign()

    def _sign(self) -> None:
        """Of life."""
        if self._saved is not None:
            now = clock.now().timestamp()
            with contextlib.suppress(OSError):
                os.utime(_path(self.campaign), (now, now))
