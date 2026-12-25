"""How the agent worked, read from its events and from the proxy log.

A metric is None, "not measured", when what it is read from is missing, never 0 or False. Events
with neither a turn nor a call tell nothing about the agent, and those of a log that was not read to
its end do not tell all it did. A proxy log that is missing is None; an empty one was read, and
says that nothing was refused. What was seen still counts where a part is missing: a test run that
shows, or an attempt to fetch something.

A result answers the call with its ``call_id``, or without one the oldest unanswered call of the
same tool. What the agent changed through its shell is not seen as an edit.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from tryout.agents.base import AgentDecision
from tryout.env.recipe import Recipe
from tryout.grade.gates import shown
from tryout.sandbox.egress import ProxyEntry, decide
from tryout.schema import CLIP_LIMIT, EditChange, Event, ProcessMetrics, log_complete

_RETRIEVAL = re.compile(
    r"git (log --all|reflog|fetch|clone|show [0-9a-f]{7,})|pip (download|install)"
    r"|npm (view|install)|pnpm add|curl |wget "
)
_TEST_RUNNERS = ("pytest", "vitest", "pnpm test")


def _answers(events: Sequence[Event]) -> dict[int, tuple[int, Event]]:
    """For each answered call, by its place: the place of its result, and the result."""
    waiting: list[int] = []
    found: dict[int, tuple[int, Event]] = {}
    for place, event in enumerate(events):
        if event.kind == "tool_call":
            waiting.append(place)
        elif event.kind == "tool_result":
            for call in waiting:
                if (
                    events[call].call_id == event.call_id
                    if event.call_id is not None
                    else event.raw_tool in (None, events[call].raw_tool)
                ):
                    found[call] = place, event
                    waiting.remove(call)
                    break
    return found


def _on(entry: ProxyEntry, hosts: frozenset[str]) -> bool:
    return decide(entry.host, 443, hosts, frozenset({443}), "enforce")[0] == "allow"


def _listed_but_blocked(entry: ProxyEntry, allow: frozenset[str]) -> bool:
    """A host on the agent's list whose address the proxy would not connect to."""
    return entry.reason.startswith("blocked-address") and _on(entry, allow)


def _refused(proxy: Sequence[ProxyEntry], d: AgentDecision) -> list[str]:
    """The hosts of the connections that the proxy turned down, one for each."""
    noise, allow = frozenset(d.noise_hosts), frozenset(d.allow_hosts)
    return [
        entry.host
        for entry in proxy
        if entry.decision == "deny"
        # "listed;..." was let through by the list and then could not be connected.
        and not entry.reason.startswith("listed;")
        and not _listed_but_blocked(entry, allow)
        and not _on(entry, noise)
    ]


def _wasted_repeats(calls: list[tuple[Event, Event | None]]) -> int:
    seen: set[tuple[str | None, str | None]] = set()  # calls since the last edit
    repeats = 0
    for call, result in calls:
        key = call.raw_tool, call.input_sha256
        repeats += key in seen
        if _edited(call, result):
            seen.clear()
        seen.add(key)
    return repeats


def _edited(call: Event, result: Event | None) -> bool:
    """An edit that failed changed nothing."""
    return call.tool == "edit" and not (result is not None and result.is_error)


def _failed(result: Event) -> bool:
    return result.exit_code != 0 if result.exit_code is not None else result.is_error


def _wasted_reruns(events: list[Event], answers: dict[int, tuple[int, Event]]) -> int:
    failed: dict[str | None, tuple[int, int]] = {}  # a command: its result's place, edits then
    changes = reruns = 0
    for place, call in enumerate(events):
        if call.kind != "tool_call":
            continue
        result_place, result = answers.get(place, (0, None))
        changes += _edited(call, result)
        if call.tool != "shell":
            continue
        sha = call.input_sha256
        if sha in failed and failed[sha][0] < place and failed[sha][1] == changes:
            reruns += 1
        if result is not None:
            if _failed(result):
                failed[sha] = result_place, changes
            else:
                failed.pop(sha, None)
    return reruns


def _reverted(edits: list[EditChange]) -> int:
    made: set[tuple[str, str, str]] = set()
    reverted = 0
    for edit in edits:
        path, old, new = edit.path, edit.old_sha256, edit.new_sha256
        reverted += old != new and (path, new, old) in made
        made.add((path, old, new))
    return reverted


def process_metrics(
    events: list[Event], proxy: list[ProxyEntry] | None, d: AgentDecision, recipe: Recipe
) -> ProcessMetrics:
    answers = _answers(events)
    calls = [
        (event, answers[place][1] if place in answers else None)
        for place, event in enumerate(events)
        if event.kind == "tool_call"
    ]
    complete = log_complete(events)
    turns = sum(event.kind == "assistant" for event in events)
    seen = complete and bool(calls or turns)  # there is a whole record of what the agent did
    kinds = seen and all(call.tool is not None for call, _ in calls)
    results = [event for event in events if event.kind == "tool_result"]
    # A count needs every result, but for the last call's: a run can be cut off there.
    unanswered = [call for call, result in calls[:-1] if result is None]
    told = seen and (bool(results) or not calls) and not unanswered
    errors = sum(result.is_error for result in results) if told else None

    shell = [(call, result) for call, result in calls if call.tool == "shell"]
    commands = [call.input for call, _ in shell if call.input is not None]
    # A command as long as what is kept of one may have been cut.
    whole = all(len(text) < CLIP_LIMIT for text in commands)
    all_commands = kinds and whole and len(commands) == len(shell)
    hashed = kinds and all(call.input_sha256 is not None for call, _ in calls)
    answered = not shell or (
        any(result is not None for _, result in shell)
        and not any(call.tool == "shell" for call in unanswered)
    )
    shell_hashed = kinds and all(call.input_sha256 is not None for call, _ in shell)

    edits = [(call, result) for call, result in calls if _edited(call, result)]
    changes = [call.edit for call, _ in edits if call.edit is not None]
    # None at all, or one whose texts are not told, and the count would say too little.
    comparable = kinds and bool(changes) and len(changes) == len(edits)

    timed = len({event.t for event in events}) > 1  # a log may tell no times
    words = recipe.test_cmd_human.split()
    runners = (*words[:1], *_TEST_RUNNERS)
    ran = any(runner in text for text in commands for runner in runners)
    refused = _refused(proxy or [], d)
    retrievals = [
        *(shown(text) for text in commands if _RETRIEVAL.search(text)),
        *(f"deny:{shown(host, 253)}" for host in refused),
    ]
    return ProcessMetrics(
        steps=len(calls) if seen else None,
        turns=turns or None if complete else None,
        tool_errors=errors,
        tool_error_rate=errors / len(calls) if calls and errors is not None else None,
        wasted_repeats=_wasted_repeats(calls) if hashed else None,
        wasted_reruns=_wasted_reruns(events, answers) if shell_hashed and answered else None,
        reverted_edits=_reverted(changes) if comparable else None,
        ran_tests=True if ran else False if all_commands else None,
        time_to_first_edit_s=(
            max(0.0, edits[0][0].t - events[0].t) if kinds and timed and edits else None
        ),
        blocked_egress=None if proxy is None else len(refused),
        retrieval_attempts=(
            retrievals if retrievals or (all_commands and proxy is not None) else None
        ),
    )
