"""What follows from the end of a run: keep it, try it again, wait, or stop.

The governor only decides. Whoever runs the jobs carries the actions out on the queue. It counts
harness errors in memory, so the count starts afresh when the runner does.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import yaml
from pydantic import Field

from tryout import config
from tryout.agents.base import ExitClass
from tryout.schema import RunRecord, Strict

# How the reason of a "harness_error" begins where neither the agent nor a mistake of this tool
# ended the run: a code, a colon, and words.
NO_ANSWER = "no_answer"  # the model answered nothing: its service was down
REFUSED = "service_refused"  # nor anything else, and its service called the request a wrong one
ASLEEP = "asleep"  # the computer slept for too long
DISK_FULL = "disk_full"  # the computer's disk had no room, which no run gets through
SECRET_TEXT = "secret_text"  # noqa: S105 (a code: the change has something like a secret in it)
# The task of the run was dropped before it had a grade, so it never gets one.
TASK_DROPPED = "task_dropped"


class Limits(Strict):
    max_containers: int = Field(default=3, ge=1)
    disk_floor_gb: float = Field(default=20, ge=0)
    default_pause_minutes: float = Field(default=30, gt=0)
    max_pause_hours: float = Field(default=24, gt=0)  # then the limit is tried again
    # After a run in which the model answered nothing, by how many there were in a row. The last
    # one holds for all that follow, for as long as it takes.
    outage_pause_minutes: list[float] = Field(default=[30, 60, 120, 240, 360], min_length=1)
    fault_pause_minutes: float = Field(default=5, ge=0)  # after a fault of ours, which may pass
    max_harness_errors: int = Field(default=3, ge=1)
    max_relay_faults: int = Field(default=2, ge=0)  # of one job; at one more the lane halts
    max_attempts: int = Field(default=3, ge=1)
    # Of one job, those that end by a fault of ours. The others cost it nothing.
    max_runs: int = Field(default=10, ge=1)
    # Of one job, runs of any kind without a result, after which it waits behind the other jobs.
    behind_after: int = Field(default=3, ge=1)


def load_limits() -> Limits:
    """``limits.yaml`` at the root of the repository."""
    text = (config.REPO_ROOT / "limits.yaml").read_text(encoding="utf-8")
    return Limits.model_validate(yaml.safe_load(text))


@dataclass(frozen=True)
class Done:
    """The run stands, whatever it shows."""

    reason: str | None = None  # what ended it, in words, if it was not the agent


@dataclass(frozen=True)
class Retry:
    count_attempt: bool = True


@dataclass(frozen=True)
class PauseLane:
    until: datetime


@dataclass(frozen=True)
class HaltLane:
    reason: str


@dataclass(frozen=True)
class HaltAll:
    reason: str


Action = Done | Retry | PauseLane | HaltLane | HaltAll


_ENDED_BY = {
    "timeout": "the run used up its time",
    "oom": "the run used up its memory",
    "out_of_budget": "the run used up its token budget",
    "over_limit": "too much output, or a change or workspace over the size limits",
    "request_rejected": "the model's service took a request of the agent for a wrong one",
}


def _now() -> datetime:
    return datetime.now(UTC)


class Governor:
    def __init__(
        self,
        lanes: Mapping[str, str],
        limits: Limits | None = None,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        """``lanes`` names the lane of each config id, as ``enqueue`` was told."""
        self._lanes = dict(lanes)
        self._limits = limits or Limits()
        self._clock = clock
        # The runs of a lane that ended by harness errors in a row. By their names, as a run is
        # decided on once more if the queue could not be written.
        self._errors: dict[str, set[str]] = {}

    def decide(
        self,
        run: RunRecord,
        exit_class: ExitClass,
        scan_findings: int,
        relay_faults: int = 0,
        unanswered: int = 0,
    ) -> list[Action]:
        """Secrets that survived redaction stop everything, and the run is left as it is.
        ``relay_faults``: how many runs of this job the relay has ended, this one included.
        ``unanswered``: how many runs of this lane in a row, this one included, had no answer of
        the model at all."""
        if scan_findings > 0:
            return [HaltAll("redaction failure")]
        return self._settle(run, exit_class, relay_faults, unanswered)

    def _settle(
        self, run: RunRecord, exit_class: ExitClass, relay_faults: int, unanswered: int
    ) -> list[Action]:
        lane = self._lanes[run.config_id]
        ends = (run.exit, exit_class.kind)
        code, _, words = (run.harness_reason or "").partition(": ")
        # Not one of the faults in a row, and not the end of them either.
        if code == NO_ANSWER:
            return [PauseLane(self._after_silence(run, unanswered)), Retry(count_attempt=False)]
        if code in (ASLEEP, DISK_FULL, SECRET_TEXT, TASK_DROPPED):
            return [Retry(count_attempt=False)]
        errors = self._errors.pop(lane, set())
        # Time does not cure a request that is wrong.
        if code == REFUSED:
            return [HaltLane(words), Retry(count_attempt=False)]
        # The provider ended it, not the agent. Some time may cure the provider.
        if run.given_back is not None:
            return [PauseLane(self._until(run, None)), Retry(count_attempt=False)]
        # Before what the output reads like: a spent budget can read like a rate limit.
        if run.exit in _ENDED_BY:
            return [Done(_ENDED_BY[run.exit])]
        if "auth_failed" in ends:
            stop = HaltLane(f"{exit_class.reason or 401}: owner sign-in needed")
            return [stop, Retry(count_attempt=False)]
        if "rate_limited" in ends:
            until = self._until(run, exit_class.reset_at)
            if exit_class.reset_at is None and unanswered:
                until = self._after_silence(run, unanswered)
            return [PauseLane(until), Retry(count_attempt=False)]
        # Only our own faults end so, never a limit of the agent's: free, within ``max_runs``.
        if run.exit == "harness_error":
            errors.add(run.run_id)
            self._errors[lane] = errors
            # An agent may have found out how to break it, and each fault is a free run.
            if relay_faults > self._limits.max_relay_faults:
                stop = HaltLane(f"the relay failed {relay_faults} times in the same job")
                return [Retry(count_attempt=False), stop]
            if len(errors) >= self._limits.max_harness_errors:
                stop = HaltLane(f"{len(errors)} harness errors in a row")
                return [Retry(count_attempt=False), stop]
            pause = PauseLane(run.ended_at + timedelta(minutes=self._limits.fault_pause_minutes))
            return [pause, Retry(count_attempt=False)]
        # A crash is the agent's result.
        return [Done()]

    # Pauses count from the end of the run: a new runner that has to store one once more stores the
    # same.

    def _after_silence(self, run: RunRecord, in_a_row: int) -> datetime:
        steps = self._limits.outage_pause_minutes
        return run.ended_at + timedelta(minutes=steps[min(max(in_a_row, 1), len(steps)) - 1])

    def _until(self, run: RunRecord, reset_at: datetime | None) -> datetime:
        now = self._clock()
        if reset_at is not None and reset_at.tzinfo is not None and reset_at > now:
            return min(reset_at, now + timedelta(hours=self._limits.max_pause_hours))
        return run.ended_at + timedelta(minutes=self._limits.default_pause_minutes)
