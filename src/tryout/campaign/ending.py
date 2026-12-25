"""How a run ended, read from what it left behind.

Whose doing it was, the harness and the relay say in their own records. The agent's log is asked
only whether the agent ended well, and without a relay which model it names. In this order:

1. A fault of ours comes first, since it may be behind everything else: ``harness_error``. The run
   says nothing about the agent and is made again.
   So is a run that a sleep of the computer spoiled: its reason begins with ``asleep``. The agent's
   time stands still in a sleep, so a run that got through one counts, also if its time was up.
   And so is one that a full disk spoiled, ``disk_full``. If it was full while the agent worked,
   commands may have failed for that, and nothing counts but that it went over a limit on what it
   leaves. If it was full only afterwards, an agent that ended by itself has its result.
2. The provider refused to go on: ``rate_limited`` or ``auth_failed``. The same.
3. The model answered nothing. No agent was at work then, however the run ended, so it is never a
   result and is made again as often as it takes. It is a ``harness_error`` too, whose reason
   begins with ``no_answer``, or with ``service_refused`` if the request itself is wrong.
4. A limit that the agent ran into is its own result: ``over_limit``, ``timeout``, ``oom`` and
   ``out_of_budget``. The change that it left is graded.
5. The provider failed at the end: ``provider_failed``. An agent asks again until its time is up,
   so this also holds for a run that waited for the provider then. It is given back. But if the
   provider took a request for a wrong one, ``request_rejected``, that is the agent's own result.
6. Otherwise the agent ended by itself, ``ok`` or ``error``.

Between 3 and 4, a run is void if something that it left looks like a secret, as that cannot be
kept. It is the agent's own doing, so ``run`` lets it pass once for each job.

A run is given back where the relay's log shows that the provider ended it after the model had begun
to answer: by an outage, or by replies that broke off and still used up the token budget. It is
made again and never graded, however often that happens. An agent might bring it about itself, as
with a request that the service cannot take and answers with an error, and no log shows whether it
did. So a job that this happens to again and again is named on the page of the day with what ended
each of its runs, and a person decides.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

from tryout import store
from tryout.agents.base import AgentAdapter, ExitClass, RawArtifacts
from tryout.campaign import clock, words
from tryout.grade.apply import HarnessVoid
from tryout.grade.gates import check_egress, shown
from tryout.queue.governor import ASLEEP, DISK_FULL, NO_ANSWER, REFUSED
from tryout.sandbox.egress import ProxyEntry, read_proxy_log
from tryout.sandbox.relay import TEMPLATE_TOKENS, RelayEntry, RelayLog, read_relay_log
from tryout.schema import AgentConfig, RunExit, RunRecord, TokenLimits

OUTAGE = "the model's service failed at the end of the run"
BROKEN_REPLIES = (
    "replies that the model's service broke off used up the token budget, which had room without "
    "them"
)
_RELAY_FAULT = "relay_failed: "
_A_NAP = timedelta(minutes=1)  # too short to spoil a run, or no sleep at all
# The relay of a run is stopped as soon as its agent has ended, and the agent's time stands still in
# a sleep. So a relay whose own time was up tells of one, seen or not.
_RELAY_ASLEEP = f"{ASLEEP}: the relay reached the end of its time, as after a sleep of the computer"
NO_ROOM = f"{DISK_FULL}: this computer's disk was full during the run"


@dataclass(frozen=True)
class Ending:
    exit: RunExit
    fault: str | None = None  # what went wrong on our side: a code, a colon, and words
    given_back: str | None = None  # why the run is made again although it was no fault of ours
    reset_at: datetime | None = None  # when the provider takes requests again, if it said so


What = Literal["limit", "ours", "secret text", "nothing"]

# What each reason that ``void_reason`` can hold says about the run, by its code, or by how it
# begins where it has none.
WHAT: dict[str, What] = {
    # The agent made too much, or left what cannot be taken safely. That is its own result.
    "agent stdout went over its cap": "limit",
    "agent stderr went over its cap": "limit",
    "proxy log went over its cap": "limit",
    "proxy stderr went over its cap": "limit",
    "workspace_over_cap": "limit",  # while the agent worked
    "workspace_too_large": "limit",
    "tree_refused": "limit",  # but see ``_NOT_READ``
    "session_tree_refused": "limit",  # the same
    "diff_too_large": "limit",
    "git_memory_capped": "limit",
    "account_id_harvest_capped": "limit",
    "redaction_budget_exceeded": "limit",
    "redaction_window_exceeded": "limit",
    "scrub_capped": "limit",
    "gitleaks_memory_capped": "limit",
    # Something was redacted in place, or a value was no use for it. The run is what it was.
    "token-shaped text left after redaction": "nothing",
    "redaction_touched_proxy_log": "nothing",  # it names the hosts that the agent asked for
    "secret_name_shortened": "nothing",
    "account_id_name_shortened": "nothing",
    "account_id_rejected": "nothing",
    "readback_secret_rejected": "nothing",
    # Our side failed.
    "output_not_saved": "ours",
    "agent_cleanup_failed": "ours",
    "sandbox_not_removed": "ours",
    "proxy_not_stopped": "ours",
    "proxy_log_unreadable": "ours",
    "proxy_log_unchecked": "ours",
    "relay_ended": "ours",
    "relay_log_incomplete": "ours",
    "tree_unreadable": "ours",
    "tree_diff_failed": "ours",
    "collection_failed": "ours",
    "redaction_failed": "ours",
    "gitleaks_killed": "ours",
    "interrupted": "ours",
    # What is left cannot be kept, as something in it looks like a secret, or as the file with the
    # agent's credentials is not what it was. That can be an accident, so the run is void. But an
    # agent can do it whenever it isn't done: ``run`` says how often it is void for that.
    "secret_in_diff": "secret text",
    "account_id_in_diff": "secret text",
    "agent.diff held a known secret form": "secret text",
    "proxy_log_holds_secret": "secret text",
    "secret_rename_failed": "secret text",
    "account_id_rename_failed": "secret text",
    "readback_secret_survived_redaction": "secret text",
    "account_id_survived_redaction": "secret text",
    "scrub_incomplete": "secret text",
    "readback_unreadable": "secret text",
    "readback_missing": "secret text",
    "readback_secret_capped": "secret text",
}
# Behind a refused tree, that it could not be read at all. The rest is what the agent left in it.
_NOT_READ = ("(collect_failed)", "(extract_failed)", "(unexpected_error)")
_CODE = re.compile(r"[a-z]+(?:_[a-z]+)*(?=: )")


def void_reasons(text: str | None) -> list[str]:
    """The reasons that ``void_reason`` is made of. They are joined by "; ", which some of them
    hold themselves: a piece that begins like no reason belongs to the one before it."""
    found: list[str] = []
    for piece in (text or "").split("; "):
        if found and not _CODE.match(piece) and _known(piece) is None:
            found[-1] += f"; {piece}"
        elif piece:
            found.append(piece)
    return found


def _known(reason: str) -> str | None:
    code = _CODE.match(reason)
    if code:
        return code[0] if code[0] in WHAT else None
    return next((start for start in WHAT if " " in start and reason.startswith(start)), None)


def _what(reason: str) -> What:
    known = _known(reason)
    if known in ("tree_refused", "session_tree_refused") and any(c in reason for c in _NOT_READ):
        return "ours"
    return "ours" if known is None else WHAT[known]


def is_secret_text(fault: str | None) -> bool:
    """Whether a run is void for something that looks like a secret."""
    known = _known(fault or "")
    return known is not None and WHAT[known] == "secret text"


def filled_the_disk(void_reason: str | None) -> bool:
    """Whether the agent was stopped as its workspace took too much of the disk."""
    return any(_known(reason) == "workspace_over_cap" for reason in void_reasons(void_reason))


def limit_reason(void_reason: str | None) -> str | None:
    """Which limit a run went over, or what was refused of what it left."""
    return next((r for r in void_reasons(void_reason) if _what(r) == "limit"), None)


def proxy_log(folder: Path) -> list[ProxyEntry] | None:
    """The connections that the agent asked for, or None if there is no log of them."""
    path = folder / "proxy.jsonl"
    return read_proxy_log(path.read_text("utf-8", "replace")) if path.is_file() else None


def models(raw: RawArtifacts, adapter: AgentAdapter, cfg: AgentConfig) -> list[str]:
    """The models that answered in a run. With a relay its log alone tells, which knows no name but
    the one that was asked for. Without one there is only the agent's own log, and the agent can
    write anything into that."""
    log = _relay_log(raw)
    if log is None:
        return [shown(name) for name in adapter.usage(raw).model_ids]
    return [cfg.model] if any(entry.model == "as-asked" for entry in log.entries) else []


def is_relay_fault(fault: str | None) -> bool:
    return fault is not None and fault.startswith(_RELAY_FAULT)


def read(
    folder: Path,
    adapter: AgentAdapter,
    cfg: AgentConfig,
    *,
    pin: str | None,
    lost: str | None = None,
) -> Ending:
    """How the run in ``folder`` ended. ``pin``: the model that has to have answered. ``lost``: what
    may have spoiled it, as ``lost_to`` said when it ended."""
    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    at_work = bool(meta.get("disk_full"))  # the agent was, on a full disk
    if at_work:
        lost = NO_ROOM
    full = lost == NO_ROOM
    reasons = void_reasons(meta["void_reason"])
    raw = RawArtifacts.of(folder)
    log = _relay_log(raw)
    # Only the facts are kept of some runs. Then nothing but those can tell.
    seen = adapter.classify_exit(raw, meta["exit"]) if raw.native.is_file() else None
    spoiled = Ending("harness_error", fault=lost) if lost else None

    if any(_known(reason) == "relay_ended" for reason in reasons):
        return spoiled or Ending("harness_error", fault=_RELAY_ASLEEP)
    if spoiled and _broke_down(reasons, seen):
        return spoiled
    fault = _fault(folder, adapter, cfg, reasons, seen, log, pin, raw)
    if fault is not None:
        return Ending("harness_error", fault=fault)
    if seen is not None and seen.kind in ("rate_limited", "auth_failed"):
        return Ending(seen.kind, reset_at=seen.reset_at)
    if log is not None and not _answered(log):
        fault = _without_an_answer(log)
        if spoiled and not fault.startswith(f"{REFUSED}: "):
            return spoiled
        return Ending("harness_error", fault=fault)
    # After all that ended a run without the agent's doing. ``run`` says how often it is void.
    if secret := next((reason for reason in reasons if is_secret_text(reason)), None):
        return Ending("harness_error", fault=NO_ROOM if full else secret)
    # Before the time limit, which the run's record tells anyway: of a change that is over a limit
    # there may be nothing to grade.
    if any(_what(reason) == "limit" for reason in reasons):
        return Ending("over_limit")
    by_itself = seen is not None and seen.kind == "ok" and not (meta["timed_out"] or meta["oom"])
    if full and (at_work or not by_itself):
        return Ending("harness_error", fault=NO_ROOM)
    waited = meta["timed_out"] and log is not None and _down_at_the_end(log)
    if meta["timed_out"] and not waited:
        return Ending("timeout")
    if meta["oom"]:
        return Ending("oom")
    if seen is None or seen.kind == "relay_failed":
        return Ending("harness_error", fault="nothing_kept: the run left nothing to go by")
    kind = "provider_failed" if waited else seen.kind
    cause = OUTAGE if kind == "provider_failed" else None
    if cause is None and cfg.limits is not None and _broken_replies_used_it_up(log, cfg.limits):
        cause = BROKEN_REPLIES
    if cause and spoiled:
        return spoiled
    return Ending(kind, given_back=cause)


def lost_to(full: bool) -> str | None:
    """What spoiled the run that ends at this moment, if it went wrong on our side: a full disk, or
    a sleep of the computer. ``full``: the disk was, at some time during the run. An agent has no
    part in that: a run begins only with a lot of room, and one that takes too much of it is
    stopped long before all of it is used up."""
    if full:
        return NO_ROOM
    slept = clock.slept()
    if slept <= _A_NAP:
        return None
    return f"{ASLEEP}: the computer slept for {words.how_long(slept)} during the run"


def _broke_down(reasons: list[str], seen: ExitClass | None) -> bool:
    """Whether Docker, the relay or our own files did not get through a sleep, or a full disk."""
    ours = any(_what(reason) == "ours" for reason in reasons)
    return ours or (seen is not None and seen.kind == "relay_failed")


def _relay_log(raw: RawArtifacts) -> RelayLog | None:
    return None if raw.relay is None else read_relay_log(raw.relay.read_text("utf-8", "replace"))


# --- What the model's service did ---


def relay_log(folder: Path) -> RelayLog | None:
    """What the relay of a kept run wrote down. None if there was no relay, or if a part of its log
    is missing."""
    log = _relay_log(RawArtifacts.of(folder))
    return log if log is not None and log.whole else None


def answered(folder: Path) -> bool | None:
    """Whether the model answered at all in a kept run, or None if there is no telling."""
    log = relay_log(folder)
    return None if log is None else _answered(log)


def silence(runs: list[RunRecord]) -> list[RunRecord]:
    """Which of these runs of a lane came after the model's last answer, the first of them first.
    It is read from their folders, so it is the same after a restart. A run of which there is no
    telling is left out."""
    row: list[RunRecord] = []
    for run in sorted(runs, key=lambda run: run.ended_at, reverse=True):
        if _was_lost_to(ASLEEP, run):
            continue
        spoke = answered(store.run_dir(run.campaign, run.run_id))
        if spoke:
            break
        if spoke is False and not found_no_room(run):
            row.append(run)
    return row[::-1]


def is_free(run: RunRecord) -> bool:
    """Whether a run is none of those that its job can have: the computer slept, or its disk was
    full, or the model's service had no room, failed or gave no answer at all."""
    if _was_lost_to(ASLEEP, run) or found_no_room(run):
        return True
    if run.exit == "rate_limited" or run.given_back is not None:
        return True
    return answered(store.run_dir(run.campaign, run.run_id)) is False


def found_no_room(run: RunRecord) -> bool:
    """Whether a run was lost to a full disk."""
    return _was_lost_to(DISK_FULL, run)


def _was_lost_to(what: str, run: RunRecord) -> bool:
    return (run.harness_reason or "").startswith(f"{what}: ")


def _answered(log: RelayLog) -> bool:
    """A reply that was cut where the budget ends is one."""
    return any(entry.outcome in ("answered", "cut") for entry in log.entries)


def came_to(run: RunRecord) -> tuple[int | None, str]:
    """How far a run came that says nothing about the agent: how many requests its model had
    answered, or None if there is no telling, and what ended it."""
    log = relay_log(store.run_dir(run.campaign, run.run_id))
    if log is None:
        return None, words.ended(run)
    answers = sum(entry.outcome in ("answered", "cut") for entry in log.entries)
    code = (run.harness_reason or "").partition(": ")[0]
    if run.exit == "out_of_budget":
        return answers, "replies that broke off used up its tokens"
    tried = [entry for entry in log.entries if entry.tries]
    by_the_service = run.given_back or run.exit == "rate_limited" or code == NO_ANSWER
    if not by_the_service or not tried:
        return answers, words.ended(run)
    # An agent that is stopped as its time is up may just have asked again.
    failed = [e for e in tried if e.outcome not in ("answered", "cut", "stopped")]
    return answers, _in_place_of_one((failed or tried)[-1])


def _without_an_answer(log: RelayLog) -> str:
    """Why the model answered nothing. Nothing of the agent's making runs before the first answer,
    so the agent has no part in it."""
    tried = [entry for entry in log.entries if entry.tries]
    if not tried:
        return "not_asked: the agent ended without a request to its model"
    refused = next((e.upstream_status for e in tried if e.outcome == "rejected"), None)
    if refused is not None:
        return f"{REFUSED}: {refused} from the model's service, to the first request of a run"
    requests = "1 request" if len(tried) == 1 else f"{len(tried)} requests"
    return f"{NO_ANSWER}: {requests}, and {_in_place_of_one(tried[-1])}"


def _in_place_of_one(entry: RelayEntry) -> str:
    """What came instead of an answer."""
    if entry.reason == "no-connection":
        return "no connection to the service"
    if entry.outcome == "allowance":
        return "the day's free allowance was used up"
    if entry.reason in ("too-big", "too-long"):
        return "the reply ran on past its limit"
    status = entry.upstream_status
    # The service has a number of its own for what went wrong, and a list of them.
    code = f", code {entry.upstream_code}" if entry.upstream_code else ""
    if entry.outcome == "rate" or status == 429:
        return f"the service had no room ({status}{code})"
    if status not in (0, 200):
        return f"the service answered with the error {status}{code}"
    return f"the reply broke off{code}" if status == 200 else "no reply came in time"


def _down_at_the_end(log: RelayLog) -> bool:
    """Whether the service was down, or had no room, when the run's time was up: its last request
    had failed or was made to wait, or hung on without a piece of a reply after one that failed."""
    for entry in reversed([entry for entry in log.entries if entry.tries]):
        if entry.outcome == "stopped" and entry.first_ms is None:
            continue
        held = entry.outcome == "refused" and entry.upstream_status == 429
        return held or entry.outcome in ("failed", "withheld")
    return False


def may_have_used(log: RelayLog) -> tuple[int, int]:
    """The input and output tokens that the service may have counted for a run without an answer.
    An error in place of a reply says that the work was not done. A request that got no reply, or
    only a part of one, stands with the relay's own estimate."""
    begun = [entry for entry in log.entries if entry.upstream_status in (0, 200)]
    return sum(entry.input_tokens for entry in begun), sum(entry.output_tokens for entry in begun)


def _fault(
    folder: Path,
    adapter: AgentAdapter,
    cfg: AgentConfig,
    reasons: list[str],
    seen: ExitClass | None,
    log: RelayLog | None,
    pin: str | None,
    raw: RawArtifacts,
) -> str | None:
    """What went wrong on our side, the relay first."""
    for reason in reasons:
        if _known(reason) == "relay_log_incomplete":
            return _RELAY_FAULT + reason.partition(": ")[2]
    if seen is not None and seen.kind == "relay_failed":
        return f"{_RELAY_FAULT}an error in the relay itself ended a request, or its log has gaps"
    if ours := next((reason for reason in reasons if _what(reason) == "ours"), None):
        return ours
    try:
        check_egress(proxy_log(folder) or [], adapter.decision())
    except HarnessVoid as open_:
        return f"egress_open: a connection was let through that is not on the list ({open_})"
    if seen is not None and log is not None and any(e.model == "other" for e in log.entries):
        return "model_mismatch: the provider answered with another model than was asked for"
    named = models(raw, adapter, cfg) if seen is not None else []
    if pin is not None and named and pin not in named:
        return f"model_mismatch: the run was to use {pin}, and its log names {', '.join(named)}"
    return None


def _broken_replies_used_it_up(log: RelayLog | None, limits: TokenLimits) -> bool:
    """Whether the run ended at its token budget, and would not have without the replies that the
    provider broke off. Those are charged at the most they can have used. Without them, the
    request that ended the run has to fit for sure: with a token for each of its bytes, as the
    relay reckons, and room for a whole reply where it was cut off in one."""
    end = log.ended if log is not None else None
    if log is None or end is None or log.ended_by != "budget" or end.reason == "requests":
        return False
    if not any(entry.counts == "estimate" for entry in log.entries):
        return False
    sure = [entry for entry in log.entries if entry.counts == "provider" and entry is not end]
    input_ = sum(entry.input_tokens for entry in sure) + end.request_bytes + TEMPLATE_TOKENS
    reply = limits.output if end.outcome == "cut" else 1
    output = sum(entry.output_tokens for entry in sure) + reply
    return input_ <= limits.budget_input and output <= limits.budget_output
