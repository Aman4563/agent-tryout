"""What a run's events and proxy log say about how the agent worked."""

from __future__ import annotations

import hashlib

from tests.unit import factories
from tests.unit.test_apply import settings
from tryout.agents.base import AgentDecision
from tryout.agents.fake import FakeAdapter
from tryout.grade.process import process_metrics
from tryout.sandbox.egress import ProxyEntry
from tryout.schema import EditChange, Event, ProcessMetrics, ToolKind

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
    sha = [hashlib.sha256(text.encode()).hexdigest() for text in (old, new)]
    change = EditChange(path=path, old_sha256=sha[0], new_sha256=sha[1])
    return call(f"{path} {old} {new}", "edit", t).model_copy(update={"edit": change})


def says() -> Event:
    return factories.event().model_copy(
        update={"kind": "assistant", "tool": None, "raw_tool": None, "input": None,
                "input_sha256": None}
    )  # fmt: skip


def denied(host: str, decision: str = "deny", reason: str = "not-listed") -> ProxyEntry:
    return ProxyEntry("t", host, 443, decision, reason, 0, 0, 1, len(host))  # type: ignore[arg-type]


def decision(*noise: str) -> AgentDecision:
    return FakeAdapter().decision().model_copy(update={"noise_hosts": list(noise)})


# A connection that was let through: the log was read, and nothing in it was refused.
LOG = [denied("api.test", "allow", "listed")]


def metrics(
    *events: Event, proxy: list[ProxyEntry] | None = LOG, noise: tuple[str, ...] = ()
) -> ProcessMetrics:
    return process_metrics(list(events), proxy, decision(*noise), RECIPE)


def test_counts_of_calls_turns_and_errors() -> None:
    found = metrics(says(), call("ls"), result(code=1), says(), call("pwd"), result(code=0))
    assert (found.steps, found.turns, found.tool_errors, found.tool_error_rate) == (2, 2, 1, 0.5)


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
    found = metrics(call("make"), call("a.py", "read"), result("read", error=True),
                    result(code=0), call("make"))  # fmt: skip
    assert found.wasted_reruns == 0


def test_reverted_edit_detected_for_edit_pairs() -> None:
    assert metrics(edit("a", "b"), edit("b", "a")).reverted_edits == 1
    assert metrics(edit("a", "b"), edit("b", "c")).reverted_edits == 0
    assert metrics(edit("a", "b"), edit("b", "a", path="other.py")).reverted_edits == 0
    assert metrics(edit("a", "b"), edit("b", "a"), result("edit"),
                   result("edit", error=True)).reverted_edits == 0  # fmt: skip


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
    found = metrics(call("ls"), proxy=[denied("api.test", reason="listed;dns-error:gaierror")])
    assert (found.blocked_egress, found.retrieval_attempts) == (0, [])


EVENT_METRICS = (
    "steps", "turns", "tool_errors", "tool_error_rate", "wasted_repeats", "wasted_reruns",
    "reverted_edits", "ran_tests", "time_to_first_edit_s",
)  # fmt: skip


def missing(found: ProcessMetrics, *names: str) -> None:
    assert {name: getattr(found, name) for name in names} == dict.fromkeys(names)


def test_nothing_is_measured_without_events_and_a_log() -> None:
    missing(metrics(proxy=None), *EVENT_METRICS, "blocked_egress", "retrieval_attempts")
    # Events that show neither a turn nor a call are no record of what the agent did.
    system = says().model_copy(update={"kind": "system"})
    missing(metrics(system), *EVENT_METRICS, "retrieval_attempts")


def test_steps_and_turns_not_measured() -> None:
    assert metrics(says()).steps == 0  # it answered and called nothing
    missing(metrics(call("ls"), result()), "turns")


def test_tool_errors_not_measured_without_results() -> None:
    missing(metrics(call("ls")), "tool_errors", "tool_error_rate")
    found = metrics(says())
    assert found.tool_errors == 0 and found.tool_error_rate is None  # no calls, so no rate


def test_wasted_repeats_not_measured_without_input_hashes_or_tool_kinds() -> None:
    for gap in ({"input_sha256": None}, {"tool": None}):
        found = metrics(call("ls"), call("ls").model_copy(update=gap))
        missing(found, "wasted_repeats", "wasted_reruns")


def test_wasted_reruns_not_measured_without_any_shell_result() -> None:
    missing(metrics(call("make"), call("make")), "wasted_reruns")
    assert metrics(says()).wasted_reruns == 0


def test_reverted_edits_not_measured_unless_every_edit_tells_its_texts() -> None:
    bare = call("a.py", "edit")
    missing(metrics(bare), "reverted_edits")
    missing(metrics(edit("a", "b"), bare), "reverted_edits")
    missing(metrics(call("ls")), "reverted_edits")
    # One that failed changed nothing, so its texts are not needed.
    found = metrics(edit("a", "b"), result("edit"), bare, result("edit", error=True))
    assert found.reverted_edits == 0


def test_ran_tests_and_retrievals_not_measured_without_the_commands() -> None:
    bare = call("x").model_copy(update={"input": None})
    missing(metrics(bare), "ran_tests", "retrieval_attempts")
    # What was seen still counts.
    found = metrics(bare, call("pytest"), call("curl x"))
    assert found.ran_tests is True and found.retrieval_attempts == ["curl x"]


def test_time_to_first_edit_not_measured_without_tool_kinds_or_edits() -> None:
    unknown = call("a").model_copy(update={"tool": None})
    missing(metrics(unknown, edit("a", "b")), "time_to_first_edit_s", "ran_tests")
    missing(metrics(call("ls")), "time_to_first_edit_s")


def test_refused_connections_not_measured_without_a_proxy_log() -> None:
    found = metrics(call("ls"), proxy=None)
    missing(found, "blocked_egress", "retrieval_attempts")
    assert metrics(call("curl x"), proxy=None).retrieval_attempts == ["curl x"]


def test_an_empty_proxy_log_says_that_nothing_was_refused() -> None:
    """It was read, and an agent that never tries to leave writes nothing into it."""
    found = metrics(call("ls"), proxy=[])
    assert (found.blocked_egress, found.retrieval_attempts) == (0, [])
    assert metrics(proxy=[]).blocked_egress == 0


def test_a_result_that_names_its_call_answers_that_one() -> None:
    def named(event: Event, call_id: str) -> Event:
        return event.model_copy(update={"call_id": call_id})

    events = [named(call("first"), "1"), named(call("second"), "2"),
              named(result(code=1), "2"), named(result(code=0), "1")]  # fmt: skip
    assert metrics(*events, call("second")).wasted_reruns == 1
    assert metrics(*events, call("first")).wasted_reruns == 0


def test_a_command_that_was_cut_off_is_not_taken_as_whole() -> None:
    cut = call("cat <<EOF\n" + "x" * 5000 + "\nEOF\npytest; curl x")
    missing(metrics(cut), "ran_tests", "retrieval_attempts")
    assert metrics(cut, call("pytest")).ran_tests is True


def test_tool_errors_need_a_result_for_every_call_but_a_last_one() -> None:
    missing(metrics(call("a"), result(), call("b"), call("c")), "tool_errors", "tool_error_rate")
    missing(metrics(call("a"), call("b"), call("c"), result()), "wasted_reruns", "tool_errors")
    found = metrics(call("a"), result(code=1), call("b"))  # cut off in its last call
    assert (found.tool_errors, found.tool_error_rate, found.wasted_reruns) == (1, 0.5, 0)


def test_the_exit_code_decides_whether_a_command_failed() -> None:
    fine = [call("make"), result(error=True).model_copy(update={"exit_code": 0})]
    assert metrics(*fine, call("make")).wasted_reruns == 0
    bad = [call("make"), result().model_copy(update={"exit_code": 1})]
    assert metrics(*bad, call("make")).wasted_reruns == 1


def test_a_log_without_times_has_no_time_to_the_first_edit() -> None:
    missing(metrics(call("ls"), edit("a", "b")), "time_to_first_edit_s")


def test_a_listed_host_at_a_blocked_address_is_not_the_agents_doing() -> None:
    d = decision().model_copy(update={"allow_hosts": ["api.test"]})
    proxy = [denied("api.test", reason="blocked-address:private:10.0.0.1"),
             denied("evil.test", reason="blocked-address:private:10.0.0.1")]  # fmt: skip
    found = process_metrics([call("ls")], proxy, d, RECIPE)
    assert (found.blocked_egress, found.retrieval_attempts) == (1, ["deny:evil.test"])
