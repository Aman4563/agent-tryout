"""What the runner waits for, and what fails and may pass. All of it goes through here, so that none
of it lasts for long without a word.

- A pause has its end, by the clock on the wall.
- Docker and the network are waited for as long as it takes, and so is room on a full disk. That
  comes first, whatever else is missing: without it nothing can be kept, and Docker shuts down. The
  wait is over once there is room for a run again, so that whoever makes it bit by bit hears of one
  standstill and not of many.
- A step that fails for want of room is tried again every few minutes, for as long as it takes too.
- What fails for another reason is tried again for ten minutes: Docker may be slow, or a file
  locked. Then a person has to look."""

from __future__ import annotations

import math
import sqlite3
import subprocess
from collections.abc import Callable
from datetime import datetime, timedelta

from tryout.campaign import clock, machine, words
from tryout.campaign.journal import Journal
from tryout.campaign.setup import Refused
from tryout.campaign.stills import Stills
from tryout.sandbox.allowance import LedgerError

PASSING = (subprocess.SubprocessError, OSError, sqlite3.OperationalError)
LONG_S = 600.0
AGAIN_S = 300.0  # between two tries of what fails for want of room


class GaveUp(RuntimeError):
    """What failed did so for ten minutes: the reason, and what the owner can do."""

    def __init__(self, said: str, campaign: str) -> None:
        self.reason = f"{said}, again and again for ten minutes"
        self.todo = f"If Docker is the reason, restart it. {words.start_again(campaign)}"
        super().__init__(f"{self.reason}. {self.todo}")


Lack = tuple[str, str]  # what is missing, and what can be done about it


def _never() -> bool:
    return False


class Patience:
    def __init__(self, campaign: str, journal: Journal, stills: Stills, floor_gb: float) -> None:
        self.campaign = campaign
        self.journal = journal
        self.stills = stills
        self._floor_gb = max(floor_gb, machine.FULL_GB)
        self._full_disk: Lack = (words.FULL, words.make_room(self._floor_gb))
        self._enough = clock.awake()  # when there was last room for a run
        self._missing: Lack | None = None  # what it stands still for
        self._quota = False  # it is room, but the disk doesn't show that
        self._failing: float | None = None  # since when, by the clock that sleeps with us

    # --- Waiting ---

    def for_docker(self, too_late: Callable[[], bool] = _never) -> bool:
        docker = words.DOCKER, words.START_DOCKER
        return self._for(lambda: None if machine.docker_answers() else docker, too_late)

    def for_network(self, too_late: Callable[[], bool]) -> bool:
        network = words.NETWORK, words.WHEN_IT_IS_BACK
        return self._for(lambda: None if machine.network_answers() else network, too_late)

    def for_room(self, too_late: Callable[[], bool]) -> bool:
        """Wait until enough of the disk is free for a run, for ten minutes. If the disk was full,
        that is waited for before all else, and without an end."""
        little = words.little_room(self._floor_gb), words.MAKE_ROOM
        return self._for(lambda: None if self._has_room() else little, too_late, longest_s=LONG_S)

    def _has_room(self) -> bool:
        enough = machine.disk_free_gb() >= self._floor_gb
        if enough:
            self._enough = clock.awake()
        return enough

    def _too_full(self) -> bool:
        """Whether the disk is full, or was, and there has been no room for a run since."""
        return not self._has_room() and machine.disk_was_full(self._enough)

    def _for(
        self,
        lacks: Callable[[], Lack | None],
        too_late: Callable[[], bool],
        longest_s: float = math.inf,
    ) -> bool:
        """Wait until nothing is missing, and before that for a full disk. False if it got too late
        meanwhile, or if it takes longer than ``longest_s``, which a full disk may."""
        waits: Lack | None = None
        since = 0.0
        while now := self._full_disk if self._too_full() else lacks():
            if now != waits:
                waits, since = now, clock.awake()
                self._stand_still(now)
            too_long = now != self._full_disk and clock.awake() - since >= longest_s
            if too_late() or too_long:
                self._missing = None
                self.stills.end()
                return False
            clock.sleep(clock.STEP_S)
            self.stills.tick()
        if self._missing is not None and not (self._quota and waits is None):
            self._go_on("The campaign goes on.")
        return True

    def _stand_still(self, lack: Lack) -> None:
        if lack != self._missing:
            self._missing = lack
            self.journal.say(f"{words.sentence(lack[0])} {lack[1]}")
            self.journal.step("waits", lack[0])
        self.stills.begin(*lack)

    def _go_on(self, text: str) -> None:
        """What was missing is there. Whatever failed until now did so for that."""
        self._missing = self._failing = None
        self._quota = False
        self.stills.end()
        self.journal.say(text)
        self.journal.step("goes on")

    def until(
        self,
        moment: datetime,
        reason: str,
        longest: timedelta,
        *,
        since: datetime | None = None,
        quiet: bool = False,
    ) -> None:
        """Wait for a time, or until it turns out to be further away than ``longest``. ``since`` and
        ``quiet`` as for ``Stills.begin``."""
        now = clock.now()
        self.journal.step("waits", f"until {moment.isoformat()}: {reason}")
        self.journal.say(
            f"{words.sentence(reason)} The campaign goes on by itself at {words.when(moment)}, in "
            f"{words.how_long(moment - now)}. Leave this running, or stop it with Ctrl-C and start "
            f"it again later with `uv run tryout run {self.campaign}`."
        )
        todo = words.goes_on(moment)
        self.stills.begin(reason, todo, since=since, until=moment, quiet=quiet)
        if clock.wait_until(moment, self.stills.tick, longest):
            self.stills.end(moment)
            self.stills.slept(clock.now() - moment, moment)
        else:
            self.stills.end()

    # --- Failing ---

    def through[T](self, do: Callable[[], T]) -> T:
        """Do it, and once more after an error that may pass. ``do`` begins again with whatever is
        not done yet."""
        while True:
            try:
                done = do()
            except (Refused, LedgerError):  # it says what a person has to do
                raise
            except Exception as error:
                if machine.for_want_of_room(error):
                    self._no_room(error)
                elif isinstance(error, PASSING):
                    self._bear(error)
                else:
                    raise
            else:
                self.works()
                return done

    def with_room[T](self, do: Callable[[], T], /) -> T:
        """Do it here and now, and again for as long as it fails for want of room: what would be
        lost if all of it was begun anew. Whatever else fails is raised."""
        waited = False
        while True:
            try:
                done = do()
            except Exception as error:
                if not machine.for_want_of_room(error):
                    raise
                waited = True
                self._no_room(error)
            else:
                if waited:  # otherwise it is not what failed
                    self.works()
                return done

    def _no_room(self, error: Exception) -> None:
        """Stand still until there is some room. A new try is due after some minutes all the same:
        a small file may fit before that, and nobody can see what is left of a quota."""
        wait = AGAIN_S
        if self._missing != self._full_disk:
            self._failing, wait = None, clock.STEP_S
            self.journal.step("failed", f"{type(error).__name__}: {error}")
        self._stand_still(self._full_disk)
        self._quota = not self._too_full()
        seen, began = machine.disk_is_full(), clock.awake()
        while clock.awake() - began < wait and (machine.disk_is_full() or not seen):
            clock.sleep(clock.STEP_S)
            self.stills.tick()

    def lost_a_run(self, began: datetime) -> None:
        """To a full disk, which may have room again by now. Such a run costs nothing and stops
        nothing, however many there are. So a row of them is told like any other standstill."""
        self.stills.begin(*self._full_disk, since=began)
        self.stills.tick()
        self.stills.end()

    def _bear(self, error: Exception) -> None:
        now, said = clock.awake(), self.journal.clean(words.failure(error))
        self.journal.step("failed", f"{type(error).__name__}: {error}")
        if self._failing is None:
            self._missing, self._failing = None, now
            self.journal.say(f"{words.sentence(said)} {words.TRIED_AGAIN}")
        elif now - self._failing >= LONG_S:
            raise GaveUp(said, self.campaign) from error
        self.stills.begin(words.FAILS, f"The last time: {said}. {words.TRIED_AGAIN}")
        clock.sleep(clock.STEP_S)
        self.stills.tick()

    def agent_starts(self) -> None:
        """Nothing stands still while an agent is at work, whatever was the matter before it. But
        the ten minutes of what failed are over only with ``works``: it may be the run that fails,
        each time that it is made."""
        if self._failing is None:
            self.works()
        else:
            self.stills.end()

    def works(self) -> None:
        """What was tried has worked, so an error from now on is a new one: after a round, and also
        after a run or a grading, which may take longer than ten minutes. On a disk that was full
        it may be only a small file that found room, and the next run still has none."""
        if self._too_full():
            self._failing = None
        elif self._failing is not None or self._missing is not None:
            self._go_on("It works again. The campaign goes on.")
