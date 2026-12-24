"""What a run's events and proxy log say about how the agent worked."""

from __future__ import annotations

import hashlib
import json

from tests.unit import factories
from tests.unit.test_apply import settings
from tryout.agents.base import AgentDecision
from tryout.agents.fake import FakeAdapter
from tryout.grade.process import process_metrics
from tryout.sandbox.egress import ProxyEntry
from tryout.schema import Event, ProcessMetrics, ToolKind

RECIPE = settings(test_cmd_human="pytest")
RAW: dict[str, str] = {"shell": "Bash", "edit": "Edit", "read": "Read"}


def call(text: str, tool: ToolKind = "shell", t: float = 1.0, raw: str | None = None) -> Event:
    return factories.event().model_copy(
        update={"t": t, "tool": tool, "raw_tool": raw or RAW[tool], "input": text[:4096],
                "input_sha256": hashlib.sha256(text.encode()).hexdigest()}
    )  # fmt: skip


def result(
    tool: ToolKind = "shell", code: int | None = None, error: bool = False, raw: str | None = None
) -> Event:
    return call("", tool, raw=raw).model_copy(
        update={"kind": "tool_result", "input": None, "input_sha256": None, "exit_code": code,
                "is_error": error or bool(code)}
    )  # fmt: skip


def edit(old: str, new: str, path: str = "a.py", t: float = 1.0) -> Event:
    body = {"file_path": path, "old_string": old, "new_string": new}
    return call(json.dumps(body), "edit", t)


def says() -> Event:
    return factories.event().model_copy(
        update={"kind": "assistant", "tool": None, "raw_tool": None, "input": None,
                "input_sha256": None}
    )  # fmt: skip


def denied(host: str, decision: str = "deny", reason: str = "not-listed") -> ProxyEntry:
    return ProxyEntry("t", host, 443, decision, reason, 0, 0, 1, len(host))  # type: ignore[arg-type]


def decision(*noise: str) -> AgentDecision:
    return FakeAdapter().decision().model_copy(update={"noise_hosts": list(noise)})


def metrics(
    *events: Event, proxy: list[ProxyEntry] | None = None, noise: tuple[str, ...] = ()
) -> ProcessMetrics:
    return process_metrics(list(events), proxy or [], decision(*noise), RECIPE)


def test_counts_of_calls_turns_and_errors() -> None:
    found = metrics(says(), call("ls"), result(code=1), says(), call("pwd"), result(code=0))
    assert (found.steps, found.turns, found.tool_errors, found.tool_error_rate) == (2, 2, 1, 0.5)
    assert metrics().tool_error_rate == 0


def test_wasted_repeat_counts_identical_calls_without_edit() -> None:
    assert metrics(call("ls"), call("ls"), call("ls")).wasted_repeats == 2
    assert metrics(call("ls"), edit("a", "b"), call("ls")).wasted_repeats == 0
    # The same input to another tool is another call.
    assert metrics(call("a.py", "read"), call("a.py")).wasted_repeats == 0
    # An edit that failed changed nothing.
    found = metrics(call("ls"), edit("a", "b"), result("edit", error=True), call("ls"))
    assert found.wasted_repeats == 1
    # The same edit twice, with no other edit between, is a repeat.
    assert metrics(edit("a", "b"), edit("a", "b")).wasted_repeats == 1


def test_calls_are_told_apart_by_the_hash_not_the_clipped_text() -> None:
    assert metrics(call("x" * 5000 + "1"), call("x" * 5000 + "2")).wasted_repeats == 0


def test_failing_rerun_without_edit() -> None:
    fails = [call("make"), result(code=2)]
    assert metrics(*fails, *fails).wasted_reruns == 1
    assert metrics(*fails, edit("a", "b"), *fails).wasted_reruns == 0
    assert metrics(call("make"), result(code=0), call("make")).wasted_reruns == 0
    # A CLI that tells no exit code says it with the error flag.
    assert metrics(call("make"), result(error=True), call("make")).wasted_reruns == 1


def test_results_go_to_the_oldest_unanswered_call_of_the_same_tool() -> None:
    both = [call("first"), call("second"), result(code=1), result(code=0)]
    assert metrics(*both, call("first")).wasted_reruns == 1
    assert metrics(*both, call("second")).wasted_reruns == 0
    # A result of another tool does not answer a shell call.
    found = metrics(call("make"), call("a.py", "read"), result("read", error=True), call("make"))
    assert found.wasted_reruns == 0


def test_reverted_edit_detected_for_edit_pairs() -> None:
    assert metrics(edit("a", "b"), edit("b", "a")).reverted_edits == 1
    assert metrics(edit("a", "b"), edit("b", "c")).reverted_edits == 0
    assert metrics(edit("a", "b"), edit("b", "a", path="other.py")).reverted_edits == 0
    assert metrics(edit("a", "b"), edit("b", "a"), result("edit"),
                   result("edit", error=True)).reverted_edits == 0  # fmt: skip
    # Without both strings there is nothing to compare.
    assert metrics(call("a.py", "edit"), call("ls")).reverted_edits is None
    assert metrics(call('{"file_path": "a.py"}', "edit")).reverted_edits is None
    assert metrics().reverted_edits is None


def test_ran_tests_matches_recipe_command() -> None:
    make = settings(test_cmd_human="nox -s tests")
    for text, ran in (("nox -s lint", True), ("python -m pytest -q", True), ("pnpm test", True),
                      ("npx vitest run", True), ("ls tests", False)):  # fmt: skip
        assert process_metrics([call(text)], [], decision(), make).ran_tests is ran, text
    assert not metrics(call("pytest.ini", "read")).ran_tests


def test_time_to_first_edit_is_from_the_first_event() -> None:
    found = metrics(call("ls", t=2.0), edit("a", "b", t=9.5), edit("c", "d", t=20.0))
    assert found.time_to_first_edit_s == 7.5
    assert metrics(call("ls")).time_to_first_edit_s is None


def test_retrieval_attempts_flagged() -> None:
    flagged = [
        "git log --all", "git reflog", "git fetch origin", "git clone x", "git show 1a2b3c4",
        "pip download x", "pip install x", "npm view x", "pnpm add x", "wget x",
        "curl https://github.com",
    ]  # fmt: skip
    for text in flagged:
        assert metrics(call(text)).retrieval_attempts == [text], text
    assert metrics(call("git status"), call("git log -3"), call("git show HEAD")
                   ).retrieval_attempts == []  # fmt: skip
    # Only what was run in a shell, and never as the agent wrote it.
    assert metrics(call("curl notes", "read")).retrieval_attempts == []
    assert metrics(call("curl \x1b[31m" + "a" * 500)).retrieval_attempts == [
        "curl \\x1b[31m" + "a" * 187 + "..."
    ]


def test_blocked_connections_are_counted_and_told() -> None:
    found = metrics(proxy=[denied("github.com"), denied("api.test", "allow", "listed")])
    assert (found.blocked_egress, found.retrieval_attempts) == (1, ["deny:github.com"])


def test_noise_hosts_not_counted_as_blocked_egress() -> None:
    proxy = [denied("stats.test"), denied("a.noise.test"), denied("STATS.test"), denied("pypi.org")]
    found = metrics(proxy=proxy, noise=("stats.test", "*.noise.test"))
    assert (found.blocked_egress, found.retrieval_attempts) == (1, ["deny:pypi.org"])


def test_a_listed_host_that_could_not_be_reached_was_not_refused() -> None:
    found = metrics(proxy=[denied("api.test", reason="listed;dns-error:gaierror")])
    assert (found.blocked_egress, found.retrieval_attempts) == (0, [])
