"""What the runner waits for, and what fails and may pass. All of it goes through here, so that none
of it lasts for long without a word.

- A pause has its end, by the clock on the wall.
- Docker and the network are waited for as long as it takes.
- What fails while Docker is there is tried again for ten minutes: Docker may be slow, a file
  locked, or the disk full and freed again. Then a person has to look."""

from __future__ import annotations

import sqlite3
import subprocess
from collections.abc import Callable
from datetime import datetime, timedelta

from tryout.campaign import clock, machine, words
from tryout.campaign.journal import Journal
from tryout.campaign.stills import Stills

PASSING = (subprocess.SubprocessError, OSError, sqlite3.OperationalError)
LONG_S = 600.0


class GaveUp(RuntimeError):
    """What failed did so for ten minutes: the reason, and what the owner can do."""

    def __init__(self, said: str, campaign: str) -> None:
        self.reason = f"{said}, again and again for ten minutes"
        first = "If Docker is the reason, restart it."
        if said == words.FULL:
            self.reason, first = f"{said}, and still was after ten minutes", "Make some room."
        self.todo = f"{first} {words.start_again(campaign)}"
        super().__init__(f"{self.reason}. {self.todo}")


def _never() -> bool:
    return False


class Patience:
    def __init__(self, campaign: str, journal: Journal, stills: Stills) -> None:
        self.campaign = campaign
        self.journal = journal
        self.stills = stills
        self._failing: float | None = None  # since when, by the clock that sleeps with us

    # --- Waiting ---

    def for_docker(self, too_late: Callable[[], bool] = _never) -> bool:
        return self.for_(machine.docker_answers, words.DOCKER, words.START_DOCKER, too_late)

    def for_network(self, too_late: Callable[[], bool]) -> bool:
        return self.for_(machine.network_answers, words.NETWORK, words.WHEN_IT_IS_BACK, too_late)

    def for_(
        self,
        there: Callable[[], bool],
        reason: str,
        todo: str,
        too_late: Callable[[], bool] = _never,
    ) -> bool:
        """Wait until it is there. False if it got too late meanwhile."""
        if there():
            return True
        self.journal.say(f"{words.sentence(reason)} {todo}")
        self.journal.step("waits", reason)
        self.stills.begin(reason, todo)
        while not there():
            if too_late():
                self.stills.end()
                return False
            clock.sleep(clock.STEP_S)
            self.stills.tick()
        # What failed until now did so for this. Not before it is there: a disk without a free byte
        # takes no stop either, and the runner would begin its ten minutes again for ever.
        self._failing = None
        self.stills.end()
        self.journal.say("The campaign goes on.")
        self.journal.step("goes on")
        return True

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
            except PASSING as error:
                self._bear(error)
            else:
                self.works()
                return done

    def _bear(self, error: Exception) -> None:
        now, said = clock.awake(), self.journal.clean(words.failure(error))
        if machine.disk_is_full():
            said = words.FULL
        then = words.MAKE_ROOM if said == words.FULL else words.TRIED_AGAIN
        self.journal.step("failed", f"{type(error).__name__}: {error}")
        if self._failing is None:
            self._failing = now
            self.journal.say(f"{words.sentence(said)} {then}")
        elif now - self._failing >= LONG_S:
            raise GaveUp(said, self.campaign) from error
        self.stills.begin(words.FAILS, f"The last time: {said}. {then}")
        clock.sleep(clock.STEP_S)
        self.stills.tick()

    def works(self) -> None:
        """What was tried has worked."""
        if self._failing is not None:
            self._failing = None
            self.stills.end()
            self.journal.say("It works again. The campaign goes on.")
