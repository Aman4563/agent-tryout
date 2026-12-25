"""What happened, in words for a person who doesn't know this tool: what it was, what it means,
and what to do about it."""

from __future__ import annotations

import errno
import math
import re
import signal
import sqlite3
import subprocess
from datetime import datetime, timedelta

from tryout import config
from tryout.grade.gates import shown
from tryout.queue.db import Job, LaneStatus
from tryout.queue.governor import (
    ASLEEP,
    DISK_FULL,
    NO_ANSWER,
    REFUSED,
    SECRET_TEXT,
    TASK_DROPPED,
)
from tryout.schema import FailureMode, RunExit, RunRecord

ENDED: dict[RunExit, str] = {
    "ok": "the agent stopped by itself",
    "error": "the agent stopped with an error",
    "timeout": "the agent used up its time",
    "oom": "the agent used up its memory",
    "out_of_budget": "the agent used up its tokens",
    "over_limit": "the agent left too much, or what cannot be kept",
    "provider_failed": "the model's service failed, and the agent got no further",
    "request_rejected": "the model's service refused a request of the agent as a wrong one",
    "rate_limited": "the model's service took no more requests",
    "auth_failed": "the model's service refused the key",
    "harness_error": "a fault of this tool or this computer ended the run",
}

# What ended a run whose reason begins with one of these: no fault of this tool.
_NO_FAULT = {
    NO_ANSWER: "the model's service gave no answer",
    TASK_DROPPED: "its task was dropped",
    REFUSED: "the model's service refused the first request",
    ASLEEP: "the run was lost to a sleep of this computer",
    DISK_FULL: "the run was lost to a full disk",
    SECRET_TEXT: "the agent left what looks like a secret",
}

# Only for results: a run that ended in another way has none.
RESULTS: dict[FailureMode, str] = {
    "resolved": "solved",
    "unread": "passes the hidden tests, and waits for a person to look at the change",
    "refused": "not solved: it passes the hidden tests, but the change was turned down",
    "gate_fail": "not solved: it broke a rule, as by changing tests or using the web",
    "timeout": "not solved: it ran out of time",
    "out_of_memory": "not solved: it ran out of memory",
    "out_of_budget": "not solved: it ran out of tokens",
    "over_limit": "not solved: it left too much, or what cannot be kept",
    "request_rejected": "not solved: the model's service refused a request",
    "no_change": "not solved: it changed nothing",
    "build_break": "not solved: with its change, the tests cannot start",
    "tests_hung": "not solved: with its change, the tests never end",
    "regression": "not solved: tests fail that passed before",
    "incomplete": "not solved: the tests for the bug still fail",
}

# Why a lane stands still, as the queue has it. Other reasons come from the governor.
ALLOWANCE = "the day's free allowance is used up"
SERVICE = "the model's service took no more requests"
OUTAGE = "the model's service failed, and some time may help"
SILENCE = "the model's service gives no answer"
OURS = "this tool or this computer failed a run, and some time may help"
UNGRADED = "a run could not be graded"
LEFTOVERS = "what a run left behind cannot be removed"
KEY_FOUND = "a key was found in what a run left"

# Why nothing goes on for now, and what there is to do about it.
DOCKER = "Docker does not answer"
START_DOCKER = "Start Docker Desktop: the campaign goes on by itself as soon as it does."
NETWORK = "the model's service cannot be reached"
WHEN_IT_IS_BACK = "The campaign goes on by itself as soon as the network is back."
FULL = "the disk is full"
LITTLE_ROOM = "too little of the disk is free"
ROOM = (FULL, LITTLE_ROOM)
BY_ITSELF = (*ROOM, SERVICE, OUTAGE)  # come and go without anybody, or with every run
FAILS = "a step fails on this computer"
TRIED_AGAIN = "It is tried again for ten minutes."
GONE = "no runner was at work, as after a crash or a power cut"
# Why a runner ended.
NO_TIME = "another run might not end in the time that you gave"
CTRL_C = "it was stopped with Ctrl-C"
_SIGNALS = {
    signal.SIGHUP: "its window was closed",
    signal.SIGTERM: "the computer was shut down, or a program ended it",
}

_CODE = re.compile(r"[a-z]+(_[a-z]+)*: ")
_STATUS = re.compile(r"[1-9][0-9]{2}(?= from the model's service|: owner sign-in)")


def plain(reason: str) -> str:
    """A reason of ours without the code that it begins with."""
    return _CODE.sub("", reason, count=1)


def ended(run: RunRecord) -> str:
    """How a run ended."""
    code = (run.harness_reason or "").partition(": ")[0]
    return _NO_FAULT.get(code, ENDED[run.exit])


def when(moment: datetime) -> str:
    """A time on the clock of whoever reads it."""
    return f"{moment.astimezone():%H:%M on %-d %B}"


def how_long(time: timedelta) -> str:
    minutes = max(1, round(time.total_seconds() / 60))
    hours, rest = divmod(minutes, 60)
    if not hours:
        return f"{minutes} min"
    return f"{hours} h {rest} min" if rest else f"{hours} h"


def count(number: int, one: str, more: str | None = None) -> str:
    return f"{number} {one if number == 1 else more or one + 's'}"


def sentence(reason: str) -> str:
    return f"{reason[:1].upper()}{reason[1:]}."


def silence(runs: list[RunRecord]) -> str:
    """An outage that lasts."""
    return (
        f"The model's service has answered none of {count(len(runs), 'run')} since "
        f"{when(runs[0].started_at)}."
    )


def silent(runs: list[RunRecord], again: datetime) -> str:
    """The notice of it."""
    return (
        f"{silence(runs)} Nothing is lost, and there is nothing to do: the campaign tries again "
        f"by itself, next at {when(again)}."
    )


def goes_on(moment: datetime) -> str:
    return f"It goes on by itself at {when(moment)}, and there is nothing to do."


def stands_still(reason: str, todo: str, since: datetime) -> str:
    return f"The campaign has stood still since {when(since)}: {reason}. {todo}".rstrip()


def has_stopped(reason: str, todo: str) -> str:
    return f"The campaign has stopped: {reason}. {todo}".rstrip()


def slept(how: timedelta) -> str:
    return f"this computer slept for {how_long(how)}"


def on_waking_up(how: timedelta) -> str:
    """The notice of it."""
    return (
        f"{sentence(slept(how))} The campaign stood still meanwhile, and goes on now. Keep the "
        "charger in and the lid open, or it sleeps again."
    )


def make_room(floor_gb: float) -> str:
    """What to do about too little room, or none at all. A run begins only with so much free."""
    return (
        f"Make room until {floor_gb:g} GB are free, and the campaign goes on by itself. Nothing is "
        "lost meanwhile."
    )


def free_now(gb: float) -> str:
    """Rounded down, or 19.96 GB would seem to be the 20 that it waits for."""
    return f"Free now: {math.floor(gb * 10) / 10:g} GB."


def is_full(floor_gb: float, at_work: bool) -> str:
    """It is, and no standstill has said so yet."""
    todo = make_room(floor_gb) if at_work else f"Make room until {floor_gb:g} GB are free."
    return f"{sentence(FULL)} {todo}"


def job(of: RunRecord | Job) -> str:
    return f"{of.task_id}, pass {of.sample} ({of.config_id})"


def waits_behind(of: RunRecord | Job, runs: int) -> str:
    """A job that is made again, but keeps no other from its turn any more."""
    return (
        f"{job(of)}, has had {count(runs, 'run')} and no result. None of them says anything about "
        "the agent, so it is made again. But all jobs that have had fewer runs come first."
    )


def many_wait(jobs: int, runs: int) -> str:
    return (
        f"{jobs} jobs have had {runs} runs or more and no result. None of those runs says anything "
        "about the agent, so they are made again, after all jobs that have had fewer."
    )


# Below what ended the runs of such a job.
LOST_TO_THE_DISK = (
    "Most of them were lost to a full disk. Another program fills it, or this agent does so itself."
)
THE_SAME = (
    "Most of them ended with an error of the service, after some answers. If other jobs got "
    "through in the same days, the agent may ask for something that the service cannot do, and "
    "more runs will not help."
)
NOT_ITS_DOING = (
    "Most of that has nothing to do with what the agent asks for, so the next run may well give a "
    "result."
)


def only_left(jobs: list[Job], campaign: str, at_work: bool, *, told: str = "") -> str:
    """All other jobs are closed, and these may never be. It has no end then, unless a person makes
    one. ``told``: where it says what ended their runs, if that is not below."""
    one = len(jobs) == 1
    tried = "; ".join(f"{job(each)}, after {count(each.ended(), 'run')}" for each in jobs)
    why = f" {told}" if told else ""
    stop = "stop the runner with Ctrl-C and " if at_work else ""
    return (
        f"Only {count(len(jobs), 'job is', 'jobs are')} left, and no run of {_it(one)} has given a "
        f"result: {tried}.{why} The campaign goes on trying for as long as you let it. To finish "
        f"without {_it(one)}, {stop}build the report with `uv run tryout report --campaign "
        f"{campaign}`. It counts what there is, and says how many runs are missing."
    )


def _it(one: bool) -> str:
    return "it" if one else "them"


def missing(runs: list[str], campaign: str) -> str:
    """Finished runs whose folders are not where they belong."""
    names = ", ".join(runs[:3]) + (f" and {len(runs) - 3} more" if len(runs) > 3 else "")
    folder, queue = config.REPO_ROOT / "runs" / campaign, config.QUEUE_DIR / f"{campaign}.sqlite"
    return (
        f"{count(len(runs), 'finished run is', 'finished runs are')} missing in {folder}: {names}. "
        "There is no other copy of a result, so nothing is started. Did the campaign run in "
        "another folder? Start it there. Was something moved? Bring it back. Is it gone for good? "
        f"Move {queue} away: the next start takes over what is there, and makes only the rest "
        "again."
    )


def other_images(tasks: list[str], others: int, campaign: str, ran: bool) -> str:
    """Images that are not those of the check. ``others``: the tasks that could still run.
    ``ran``: there are runs of this campaign."""
    one = len(tasks) == 1
    found = (
        f"The image of {tasks[0]} is not the one that the task was checked in, so its tests"
        if one
        else f"The images of {', '.join(tasks)} are not those that these tasks were checked in, "
        "so their tests"
    )
    said = (
        f"{found} could end in another way. A new build does not give an old image back, and a "
        "frozen task is not checked again."
    )
    if not others:
        then = (
            f"`uv run tryout report --campaign {campaign}` reports what has run."
            if ran
            else "Nothing has run yet: a campaign needs tasks that are checked with the images "
            "that are here, and these are not."
        )
        return f"{said} That leaves no task to run. {then}"
    more = "" if one else " Do the same for each of the others."
    return (
        f"{said} To go on without {_it(one)}, run `uv run tryout freeze --drop {tasks[0]} "
        f'--harness-fault "its image is gone"`.{more} Then start again, and commit '
        "tasks/drops.jsonl with the results. The report names what was left out, and why."
    )


# Before the command to go on, after a refusal: alone, it would be refused again.
PUT_RIGHT = "Put that right first"


def left_out(tasks: list[str]) -> str:
    one = len(tasks) == 1
    return (
        f"{', '.join(tasks)} {'was' if one else 'were'} dropped for a fault of this tool: "
        f"{'it is' if one else 'they are'} run and graded no more, and nothing that was left to "
        "grade counts against the agent."
    )


def start_again(campaign: str) -> str:
    return f"Go on with `uv run tryout run {campaign}`: every finished run is kept."


def signalled(number: int | None) -> str:
    """Why a runner was stopped from outside. None: by Ctrl-C."""
    return CTRL_C if number is None else _SIGNALS.get(signal.Signals(number), CTRL_C)


def failure(error: BaseException) -> str:
    """What a computer or its Docker did not do, for a person."""
    if isinstance(error, subprocess.TimeoutExpired):
        return f"`{_command(error.cmd)}` did not end within {error.timeout:g} seconds"
    if isinstance(error, subprocess.CalledProcessError):
        said = (error.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        why = shown(said[-1]) if said else f"exit code {error.returncode}"
        return f"`{_command(error.cmd)}` failed, {why}"
    if isinstance(error, OSError):
        if error.errno in (errno.ENOSPC, errno.EDQUOT):
            return FULL
        where = f", {error.filename}" if error.filename else ""
        return shown(f"{error.strerror or error}{where}")
    if isinstance(error, sqlite3.Error):
        return f"the campaign's queue cannot be used, {error}"
    return shown(f"{type(error).__name__}: {error}")


def _command(argv: object) -> str:
    return " ".join(str(part) for part in argv[:2]) if isinstance(argv, list) else str(argv)


def _refused(status: int, campaign: str) -> str:
    """The service takes no request at all, and says so with this status."""
    name = f"the model's name in campaigns/{campaign}.yaml"
    if status in (404, 410):
        look = f"It does not know the model, or no longer has it. Compare {name} with its list."
    elif status == 403:
        look = (
            f"The key may not be allowed to use this model: check that in the service's settings, "
            f"and {name}."
        )
    else:
        look = (
            f"Look on its page whether it has changed what it takes, and check {name}. A new key "
            "is stored with `uv run tryout secrets cloudflare`."
        )
    return (
        f"The model's service refused the first request of a run with the status {status}, so "
        f"waiting does not help. {look}"
    )


def is_open(lane: LaneStatus) -> bool:
    """Whether it has jobs left, or a key was found that a person has to hear of, if in its last
    run."""
    return lane.done + lane.dropped < lane.total or lane.reason == KEY_FOUND


def stopped(reason: str, campaign: str) -> str:
    """Why nothing goes on without a person, and what that person can do."""
    log = config.LOGS / f"{campaign}.jsonl"
    then = f"Then go on with `uv run tryout run {campaign} --resume`."
    look = f"What went wrong is in {log}, line by line, the last at the end. {then}"
    status = _STATUS.match(reason)
    if status is not None and "sign-in" in reason:
        return (
            f"The model's service refuses the stored key, with the status {status[0]}. Store a new "
            f"one with `uv run tryout secrets cloudflare`. {then}"
        )
    if status is not None:
        return f"{_refused(int(status[0]), campaign)} {then}"
    if reason == KEY_FOUND:
        return (
            f"In what a run left, there was a key: publish nothing from runs/{campaign} before "
            "somebody knows how it got there. It is removed from there, but it should never have "
            f"got that far. {look}"
        )
    if reason == UNGRADED:
        return (
            "A run is kept but could not be graded three times in a row, which is no fault of the "
            f"agent's. The run is not lost, and is graded first when you go on. {look}"
        )
    if reason == LEFTOVERS:
        return f"What a run left in Docker cannot be removed. Restarting Docker may help. {look}"
    if "the relay failed" in reason:
        return (
            f"In the same job {reason.partition(' in ')[0]}. It stands between the agent and its "
            f"model and is a part of this tool, so this is no fault of the agent's. {look}"
        )
    if "harness errors in a row" in reason:
        number = reason.split()[0]
        return f"{number} runs in a row failed by a fault of this tool or this computer. {look}"
    return f"The queue says: {reason}. {look}"
