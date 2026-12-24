"""How the agent worked, read from its events and from the proxy log.

A result does not say which call it answers, so it goes to the oldest unanswered call of the same
tool. What the agent changed through its shell is not seen as an edit.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence

from tryout.agents.base import AgentDecision
from tryout.env.recipe import Recipe
from tryout.grade.gates import shown
from tryout.sandbox.egress import ProxyEntry, decide
from tryout.schema import Event, ProcessMetrics

_RETRIEVAL = re.compile(
    r"git (log --all|reflog|fetch|clone|show [0-9a-f]{7,})|pip (download|install)"
    r"|npm (view|install)|pnpm add|curl |wget "
)
_TEST_RUNNERS = ("pytest", "vitest", "pnpm test")
# The two sides of an edit, as the CLIs name them.
_EDIT_KEYS = (("old_string", "new_string"), ("oldString", "newString"), ("old", "new"))
_PATH_KEYS = ("file_path", "filePath", "path")


def _answers(events: Sequence[Event]) -> dict[int, tuple[int, Event]]:
    """For each answered call, by its place: the place of its result, and the result."""
    waiting: list[int] = []
    found: dict[int, tuple[int, Event]] = {}
    for place, event in enumerate(events):
        if event.kind == "tool_call":
            waiting.append(place)
        elif event.kind == "tool_result":
            for call in waiting:
                if event.raw_tool in (None, events[call].raw_tool):
                    found[call] = place, event
                    waiting.remove(call)
                    break
    return found


def _edit_of(text: str | None) -> tuple[str, str, str] | None:
    """(file, old text, new text) of an edit, if its input tells both texts."""
    try:
        body = json.loads(text or "")
    except (ValueError, RecursionError):
        return None
    if not isinstance(body, dict):
        return None
    path = next((str(body[key]) for key in _PATH_KEYS if key in body), "")
    for old, new in _EDIT_KEYS:
        if isinstance(body.get(old), str) and isinstance(body.get(new), str):
            return path, body[old], body[new]
    return None


def _refused(proxy: Sequence[ProxyEntry], noise_hosts: list[str]) -> list[str]:
    """The hosts of the connections that the proxy turned down, one for each."""
    noise = frozenset(noise_hosts)
    return [
        entry.host
        for entry in proxy
        if entry.decision == "deny"
        # "listed;..." was let through by the list and then could not be connected.
        and not entry.reason.startswith("listed;")
        and decide(entry.host, 443, noise, frozenset({443}), "enforce")[0] == "deny"
    ]


def process_metrics(
    events: list[Event], proxy: list[ProxyEntry], d: AgentDecision, recipe: Recipe
) -> ProcessMetrics:
    answers = _answers(events)
    words = recipe.test_cmd_human.split()
    runners = (*words[:1], *_TEST_RUNNERS)
    seen: set[tuple[str | None, str]] = set()  # calls since the last edit
    failed: dict[str, tuple[int, int]] = {}  # a failed command: its result's place, edits then
    edits: set[tuple[str, str, str]] = set()
    readable_edits = changes = steps = repeats = reruns = reverted = 0
    ran_tests = False
    first_edit: float | None = None
    retrievals: list[str] = []
    for place, event in enumerate(events):
        if event.kind != "tool_call":
            continue
        steps += 1
        result_place, result = answers.get(place, (0, None))
        # An edit that failed changed nothing.
        edited = event.tool == "edit" and not (result and result.is_error)
        if (sha := event.input_sha256) is not None:
            key = (event.raw_tool, sha)
            repeats += key in seen
            if edited:
                seen.clear()
            seen.add(key)
        if edited:
            changes += 1
            if first_edit is None:
                first_edit = max(0.0, event.t - events[0].t)
            if (edit := _edit_of(event.input)) is not None:
                readable_edits += 1
                path, old, new = edit
                reverted += old != new and (path, new, old) in edits
                edits.add(edit)
        if event.tool != "shell":
            continue
        text = event.input or ""
        ran_tests = ran_tests or any(runner in text for runner in runners)
        if _RETRIEVAL.search(text):
            retrievals.append(shown(text))
        if sha is None:
            continue
        if sha in failed and failed[sha][0] < place and failed[sha][1] == changes:
            reruns += 1
        if result is not None:
            code = result.exit_code
            if code != 0 if code is not None else result.is_error:
                failed[sha] = result_place, changes
            else:
                failed.pop(sha, None)
    errors = sum(event.kind == "tool_result" and event.is_error for event in events)
    refused = _refused(proxy, d.noise_hosts)
    return ProcessMetrics(
        steps=steps,
        turns=sum(event.kind == "assistant" for event in events),
        tool_errors=errors,
        tool_error_rate=errors / steps if steps else 0.0,
        wasted_repeats=repeats,
        wasted_reruns=reruns,
        reverted_edits=reverted if readable_edits else None,
        ran_tests=ran_tests,
        time_to_first_edit_s=first_edit,
        blocked_egress=len(refused),
        retrieval_attempts=[*retrievals, *(f"deny:{shown(host, 253)}" for host in refused)],
    )
