"""What happened, in words for a person who doesn't know this tool: what it was, what it means,
and what to do about it."""

from __future__ import annotations

import re
from datetime import datetime, timedelta

from tryout import config
from tryout.queue.governor import NO_ANSWER, REFUSED, SECRET_TEXT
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
    REFUSED: "the model's service refused the first request",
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
    "provider_failed": "not solved: the model's service failed",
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
UNGRADED = "a run could not be graded"
LEFTOVERS = "what a run left behind cannot be removed"
KEY_FOUND = "a key was found in what a run left"
DISK = "disk"  # the governor's word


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


def silent(runs: list[RunRecord], again: datetime) -> str:
    """The notice of an outage that lasts."""
    return (
        f"The model's service has answered none of {count(len(runs), 'run')} since "
        f"{when(runs[0].started_at)}. Nothing is lost, and there is nothing to do: the campaign "
        f"tries again by itself, next at {when(again)}."
    )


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


def stopped(reason: str, campaign: str, floor_gb: float) -> str:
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
    if reason == DISK:
        return f"Less than {floor_gb:g} GB of the disk are free. Make some room. {then}"
    if reason == KEY_FOUND:
        return (
            "In what a run left, there was a key. It is removed from there, but it should never "
            f"have got that far. Publish nothing from runs/{campaign} before somebody knows how. "
            + look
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
