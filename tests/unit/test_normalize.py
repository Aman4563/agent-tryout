"""The log reader against what the real OpenCode wrote. Its model's replies came from a script
(``tests/e2e/scenarios.py``), so what a run did is known without asking the reader."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from tests.e2e.scenarios import CALC, FIXTURES, SCENARIOS
from tests.unit.test_apply import settings as recipe
from tryout.agents.base import ExitClass, RawArtifacts
from tryout.agents.normalize import CANONICAL_TOOLS, read_log
from tryout.agents.opencode import MODEL, OpenCodeAdapter
from tryout.grade.apply import FilteredDiff
from tryout.grade.gates import gate_hits
from tryout.grade.process import process_metrics
from tryout.sandbox.relay import read_relay_log
from tryout.schema import EditChange, Event, ProcessMetrics

ADAPTER = OpenCodeAdapter()
RECORDED = [pytest.param(name, id=name) for name in SCENARIOS]


def raw(name: str) -> RawArtifacts:
    return RawArtifacts.of(FIXTURES / name)


def events(name: str) -> list[Event]:
    return list(ADAPTER.normalize(raw(name)))


def exit_code(name: str) -> int:
    code = json.loads((FIXTURES / name / "meta.json").read_text())["exit"]
    assert type(code) is int
    return code


def measured(told: list[Event]) -> ProcessMetrics:
    return process_metrics(told, [], ADAPTER.decision(), recipe(test_cmd_human="pytest"))


def metrics(name: str) -> ProcessMetrics:
    return measured(events(name))


@pytest.mark.parametrize("name", RECORDED)
def test_golden_trajectory(name: str) -> None:
    """UPDATE_GOLDEN=1 writes them anew. Read the difference before it goes in."""
    golden = FIXTURES / name / "expected.trajectory.jsonl"
    lines = "".join(event.model_dump_json() + "\n" for event in events(name))
    if os.environ.get("UPDATE_GOLDEN"):
        golden.write_text(lines, encoding="utf-8")
    assert lines == golden.read_text(encoding="utf-8")


class Seen(NamedTuple):
    """What the script makes the agent do."""

    calls: str
    turns: int | None
    errors: int | None = 0
    exit: str = "ok"
    agree: bool | None = True  # None: one of the two does not know what every reply took


SEEN = {
    "fix": Seen("read edit bash", 4),
    # The second glob is the subagent's.
    "every-tool": Seen(
        "read glob grep todowrite task glob write read write edit bash skill", 13, errors=1
    ),
    "edits": Seen("read edit edit edit edit edit", 7, errors=1),
    # A command that fails is no error of the tool. One that had to be stopped is.
    "wrong-calls": Seen(
        "webfetch websearch look_it_up read read read bash bash", 9, errors=7
    ),
    "cut-in-a-call": Seen("read write edit bash", 5, errors=1),
    "words": Seen("bash bash", 3),
    "throttled": Seen("read edit bash", 4),
    "no-room": Seen("read", 1, exit="rate_limited"),
    "allowance": Seen("read edit", 2, exit="rate_limited"),
    "refused-key": Seen("", None, errors=None, exit="auth_failed"),
    "out-of-budget": Seen(
        "read edit bash bash bash bash bash bash bash", 9, exit="out_of_budget"
    ),
    "cut-by-budget": Seen("read", 2, exit="out_of_budget"),
    # The reply that broke off in a call is not a call.
    "errors-that-pass": Seen("read edit bash", 4, agree=None),
    "long-history": Seen("read edit bash", 4),
    "out-of-time": Seen("read", 2, exit="error", agree=None),
    "subagent-out-of-time": Seen("read task bash", 3, errors=None, exit="error", agree=None),
    "held-out-of-time": Seen("read", 1, exit="error"),
    # It was killed before it could take in the third reply.
    "cut-in-a-line": Seen("read bash", 2, exit="error", agree=False),
}  # fmt: skip


@pytest.mark.parametrize("name", RECORDED)
def test_what_the_agent_did(name: str) -> None:
    seen, found, told = SEEN[name], metrics(name), events(name)
    calls = [event for event in told if event.kind == "tool_call"]
    assert [call.raw_tool for call in calls] == seen.calls.split()
    assert (found.steps, found.turns, found.tool_errors) == (
        len(calls) or None, seen.turns, seen.errors
    )  # fmt: skip
    assert ADAPTER.classify_exit(raw(name), exit_code(name)).kind == seen.exit
    assert ADAPTER.usage(raw(name)).sources_agree is seen.agree


@pytest.mark.parametrize("name", RECORDED)
def test_times_begin_at_zero_and_results_follow_their_calls(name: str) -> None:
    told = events(name)
    times = [event.t for event in told]
    assert times[0] == 0 and times == sorted(times) and times[-1] < 60
    waiting: set[str | None] = set()
    for event in told:
        if event.kind == "tool_call":
            assert event.call_id not in waiting
            waiting.add(event.call_id)
        elif event.kind == "tool_result":
            waiting.remove(event.call_id)
    # Only the time limit cuts off a call.
    assert bool(waiting) == (name == "subagent-out-of-time")


def tools(name: str) -> set[str]:
    printed = [json.loads(line) for line in raw(name).native.read_text().splitlines()[:-1]]
    return {line["part"]["tool"] for line in printed if line["type"] == "tool_use"}


def test_every_tool_that_opencode_offers_was_recorded_and_is_known() -> None:
    offered = next(
        event.output.partition("Available tools: ")[2].rstrip(".").split(", ")
        for event in events("wrong-calls")
        if event.output and "Available tools: " in event.output
    )
    assert tools("every-tool") | tools("wrong-calls") == set(offered)
    assert set(offered) - {"invalid"} <= set(CANONICAL_TOOLS["opencode"])


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def test_an_edit_tells_what_it_replaced() -> None:
    subtract, add = sha("return a - b"), sha("return a + b")
    calc = "toy/calc.py"
    assert [
        event.edit for event in events("edits") if event.raw_tool == "edit" and event.input
    ] == [
        None,  # it failed
        EditChange(path=calc, old_sha256=subtract, new_sha256=add),
        EditChange(path=calc, old_sha256=add, new_sha256=subtract),
        EditChange(path=calc, old_sha256=sha("a: int"), new_sha256=sha("a: float")),
        EditChange(path="toy/new.py", old_sha256=sha(""), new_sha256=sha("NEW = 1\n")),
    ]
    assert metrics("edits").reverted_edits == 1
    assert metrics("fix").reverted_edits == 0


def test_a_file_that_was_written_over_is_not_told() -> None:
    new, over = (event.edit for event in events("every-tool")
                 if event.raw_tool == "write" and event.kind == "tool_call")  # fmt: skip
    assert new == EditChange(path="notes.md", old_sha256=sha(""), new_sha256=sha("add is wrong\n"))
    assert over is None
    assert metrics("every-tool").reverted_edits is None


def test_an_attempt_to_use_the_web_is_seen_though_opencode_has_no_such_tool() -> None:
    hits = gate_hits(FilteredDiff(""), events("wrong-calls"), recipe()).hits
    assert {(hit.gate, hit.evidence.split(" at ")[0]) for hit in hits} == {
        ("web_use", "webfetch"), ("web_use", "websearch")
    }  # fmt: skip
    assert not gate_hits(FilteredDiff(""), events("every-tool"), recipe()).hits


def test_a_summary_of_the_history_is_no_turn_of_the_agent() -> None:
    (summary,) = [event for event in events("long-history")[1:] if event.kind == "system"]
    assert summary.output is not None and summary.output.startswith("Goal: ")
    # Without an export, what OpenCode says after a summary tells it.
    assert [e.kind for e in alone("long-history") if e.output == summary.output] == ["system"]
    assert not any("Continue if" in (event.output or "") for event in events("long-history"))


def alone(name: str) -> list[Event]:
    """The events when there is no export."""
    whole = raw(name)
    return list(ADAPTER.normalize(RawArtifacts(whole.native, whole.stderr, None, {})))


def test_without_an_export_the_lines_tell_the_rest() -> None:
    def shown(told: list[Event]) -> list[tuple[Any, ...]]:
        return [(e.kind, e.raw_tool, e.input_sha256, e.output_sha256, e.tokens) for e in told
                if e.kind != "thinking"]  # fmt: skip

    for name in ("fix", "edits", "wrong-calls", "long-history", "out-of-budget"):
        assert shown(alone(name)) == shown(events(name))[1:], name


def test_a_subagents_work_is_told_or_said_to_be_missing() -> None:
    told = [(e.kind, e.tool, e.raw_tool) for e in events("every-tool") if e.raw_tool]
    begins, ends = (
        told.index(("tool_call", "subagent", "task")),
        told.index(("tool_result", "subagent", "task")),
    )
    assert told[begins + 1 : ends] == [
        ("tool_call", "search", "glob"), ("tool_result", "search", "glob")
    ]  # fmt: skip
    # Nobody knows what kind of calls it made, so no metric may say.
    (call,) = [e for e in alone("every-tool") if e.raw_tool == "task" and e.kind == "tool_call"]
    assert call.tool is None
    usage = ADAPTER.usage(RawArtifacts(raw("every-tool").native, Path(), None, {}))
    assert (usage.input_tokens, usage.output_tokens) == (None, None)


# --- How it ended ---


def with_relay_log(tmp_path: Path, of: str, for_run: str) -> RawArtifacts:
    folder = shutil.copytree(FIXTURES / for_run, tmp_path / "run")
    shutil.copy(FIXTURES / of / "relay.jsonl", folder / "relay.jsonl")
    return RawArtifacts.of(folder)


def test_what_the_agent_says_or_prints_does_not_tell_how_it_ended(tmp_path: Path) -> None:
    """It says, and its commands print, what a refusal by the provider sounds like."""
    said = " ".join(event.output or "" for event in events("words"))
    for words in ("429 passed", "401 tests passed", "usage limit reached", "rate limit exceeded",
                  "not logged in", "401 Unauthorized, invalid token"):  # fmt: skip
        assert words in said
    for code, kind in ((0, "ok"), (1, "error"), (None, "error")):
        assert ADAPTER.classify_exit(raw("words"), code) == ExitClass(kind, None)  # type: ignore[arg-type]
    # The same run, but the relay did record a refusal.
    refused = with_relay_log(tmp_path, "allowance", "words")
    assert ADAPTER.classify_exit(refused, 0).kind == "rate_limited"


def test_an_error_that_the_agent_wrote_into_its_log_gives_no_other_try(tmp_path: Path) -> None:
    folder = shutil.copytree(FIXTURES / "fix", tmp_path / "run")
    line = (FIXTURES / "allowance" / "native.ndjson").read_text().splitlines()[-1]
    assert json.loads(line)["type"] == "error"
    with open(folder / "native.ndjson", "a") as native:
        native.write(line + "\n")
    assert ADAPTER.classify_exit(RawArtifacts.of(folder), 1) == ExitClass("error", None)


def test_an_error_of_the_session_counts_and_one_of_a_subagent_does_not(tmp_path: Path) -> None:
    """A subagent that fails is a result for the agent, which goes on."""
    folder = shutil.copytree(FIXTURES / "every-tool", tmp_path / "run")
    main, child = sessions(raw("every-tool"))
    assert "parentID" not in main["info"] and "parentID" in child["info"]
    error = {"name": "APIError", "data": {"message": "It broke."}}
    for broken, kind in ((child, "ok"), (main, "error")):
        broken["messages"][-1]["info"]["error"] = error
        (folder / "exports" / "0.out").write_text(json.dumps(main) + "\n" + json.dumps(child))
        whole = RawArtifacts.of(folder)
        assert ADAPTER.classify_exit(whole, 0).kind == kind
        assert "APIError: It broke." in [event.output for event in ADAPTER.normalize(whole)]


def test_without_the_relays_log_nothing_is_a_refusal(tmp_path: Path) -> None:
    folder = shutil.copytree(FIXTURES / "allowance", tmp_path / "run")
    (folder / "relay.jsonl").unlink()
    assert ADAPTER.classify_exit(RawArtifacts.of(folder), 1) == ExitClass("error", None)


def test_when_the_provider_takes_requests_again() -> None:
    def over(name: str) -> datetime:
        ended = read_relay_log((FIXTURES / name / "relay.jsonl").read_text()).ended
        assert ended is not None
        return datetime.fromisoformat(ended.ts) + timedelta(milliseconds=ended.ms)

    midnight = ADAPTER.classify_exit(raw("allowance"), 1).reset_at
    assert midnight is not None and midnight.tzinfo == UTC
    assert (midnight.hour, midnight.minute, midnight.second) == (0, 0, 0)
    assert timedelta(0) < midnight - over("allowance") <= timedelta(days=1)
    hour = ADAPTER.classify_exit(raw("no-room"), 1).reset_at
    assert hour == over("no-room") + timedelta(hours=1)


def test_a_refusal_without_a_time_names_none(tmp_path: Path) -> None:
    whole = with_relay_log(tmp_path, "no-room", "no-room")
    assert whole.relay is not None
    log = whole.relay.read_text()
    whole.relay.write_text(log.replace('"retry_after_s":3600', '"retry_after_s":null'))
    assert log != whole.relay.read_text()
    assert ADAPTER.classify_exit(whole, 1) == ExitClass("rate_limited", None)


# --- What it used ---


@pytest.mark.parametrize("name", RECORDED)
def test_the_models_name_is_recorded(name: str) -> None:
    usage = ADAPTER.usage(raw(name))
    assert usage.model_ids == ([] if name == "refused-key" else [MODEL])
    assert (usage.cost_usd, usage.cost_source) == (0.0, "free")


def test_usage_is_the_providers_count(tmp_path: Path) -> None:
    usage = ADAPTER.usage(raw("every-tool"))
    counted = [json.loads(line) for line in
               (FIXTURES / "every-tool" / "relay.jsonl").read_text().splitlines()][:-1]  # fmt: skip
    assert usage.input_tokens == sum(entry["input_tokens"] for entry in counted)
    assert usage.output_tokens == sum(entry["output_tokens"] for entry in counted)
    assert (usage.cache_read_tokens, usage.cache_write_tokens) == (0, None)
    assert usage.duration_ms == round(events("every-tool")[-1].t * 1000)


def test_a_request_that_was_not_counted_leaves_the_usage_unknown() -> None:
    usage = ADAPTER.usage(raw("errors-that-pass"))
    assert (usage.input_tokens, usage.output_tokens, usage.cache_read_tokens) == (None,) * 3


def test_without_the_relays_log_opencodes_own_sum_stands_alone() -> None:
    whole = raw("fix")
    usage = ADAPTER.usage(RawArtifacts(whole.native, whole.stderr, None, whole.exports))
    assert (usage.input_tokens, usage.output_tokens) == (
        ADAPTER.usage(whole).input_tokens, ADAPTER.usage(whole).output_tokens
    )  # fmt: skip
    assert (usage.sources_agree, usage.cache_read_tokens) == (None, None)


def test_cached_tokens_and_reasoning_are_part_of_the_sum(tmp_path: Path) -> None:
    """OpenCode takes them out of its counts of what went in and what came out."""
    native = tmp_path / "native"
    tokens = {"input": 10, "output": 5, "reasoning": 3, "cache": {"read": 100, "write": 7}}
    part = {"id": "p", "messageID": "m", "type": "step-finish", "tokens": tokens}
    native.write_text(json.dumps({"type": "step_finish", "timestamp": 1.8e12, "part": part}))
    usage = ADAPTER.usage(only(native))
    assert (usage.input_tokens, usage.output_tokens) == (117, 8)
    assert [event.tokens for event in read_log(only(native)).events] == [8]


@pytest.mark.parametrize(("factor", "agree"), [(1.009, True), (1.011, False), (0.98, False)])
def test_sources_agree_within_one_percent(tmp_path: Path, factor: float, agree: bool) -> None:
    folder = shutil.copytree(FIXTURES / "cut-by-budget", tmp_path / "run")
    lines = [json.loads(line) for line in (folder / "relay.jsonl").read_text().splitlines()]
    for entry in lines[:-1]:
        entry["input_tokens"] = round(entry["input_tokens"] * factor)
    (folder / "relay.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines))
    assert ADAPTER.usage(RawArtifacts.of(folder)).sources_agree is agree


# --- Logs that are cut off, damaged or made up ---


@pytest.mark.parametrize("name", ["fix", "every-tool", "wrong-calls"])
def test_partial_stream_normalizes(tmp_path: Path, name: str) -> None:
    """Cut anywhere, the events are those of the whole lines before the cut."""
    whole = raw(name).native.read_bytes()
    part = tmp_path / "native.ndjson"
    before = -1
    for cut in [*range(0, len(whole), 397), len(whole)]:
        part.write_bytes(whole[:cut])
        found = [(e.kind, e.input_sha256, e.output_sha256) for e in read_log(only(part)).events]
        assert len(found) >= before
        before = len(found)
    assert found == [(e.kind, e.input_sha256, e.output_sha256) for e in alone(name)]


def only(native: Path) -> RawArtifacts:
    return RawArtifacts(native, native, None, {})


def sessions(whole: RawArtifacts) -> list[Any]:
    text = whole.exports["0"].read_text()
    return [json.loads(part) for part in re.split(r"(?m)(?<=^}\n)", text) if part.strip()]


def damaged(name: str, change: Callable[[Any], Any], folder: Path) -> RawArtifacts:
    whole = raw(name)
    lines = [json.dumps(change(json.loads(line))) for line in whole.native.read_text().splitlines()]
    (folder / "native.ndjson").write_text("\n".join(lines))
    exported = "\n".join(json.dumps(change(session)) for session in sessions(whole))
    (folder / "0.out").write_text(exported)
    return RawArtifacts(folder / "native.ndjson", folder / "err", None, {"0": folder / "0.out"})


JSON = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats() | st.text(max_size=9)
    | st.sampled_from(["\ud800", "tool", "text", "task", "invalid", "error", "completed", "/"]),
    lambda inner: st.lists(inner, max_size=3)
    | st.dictionaries(st.sampled_from(["id", "state", "input", "time", "tool", "x"]), inner),
    max_leaves=8,
)  # fmt: skip


@settings(max_examples=60, deadline=None)
@given(data=st.data(), name=st.sampled_from(["every-tool", "wrong-calls", "allowance"]))
def test_a_damaged_log_is_read_as_far_as_it_goes(
    tmp_path_factory: pytest.TempPathFactory, data: st.DataObject, name: str
) -> None:
    """Any part of it can be anything: the agent works where it is written."""
    odds = data.draw(st.sampled_from([0.01, 0.05, 0.3]))
    random = data.draw(st.randoms(use_true_random=False))
    pool = data.draw(st.lists(JSON, min_size=1, max_size=6))

    def change(value: Any) -> Any:
        if random.random() < odds:
            return random.choice(pool)
        if isinstance(value, dict):
            return {key: change(item) for key, item in value.items()}
        return [change(item) for item in value] if isinstance(value, list) else value

    whole = damaged(name, change, tmp_path_factory.mktemp("log"))
    told = list(ADAPTER.normalize(whole))
    times = [event.t for event in told]
    assert times == sorted(times) and times[:1] in ([], [0.0])
    assert all(Event.model_validate_json(event.model_dump_json()) == event for event in told)
    ADAPTER.usage(whole)
    assert ADAPTER.classify_exit(whole, 1) == ExitClass("error", None)


def line(number: int, **state: Any) -> bytes:
    part = {"id": f"p{number}", "messageID": f"m{number}", "type": "tool", "tool": "bash",
            "state": {"status": "completed", "input": {"command": "ls"}, **state}}  # fmt: skip
    return json.dumps({"type": "tool_use", "timestamp": 1.8e12 + number, "part": part}).encode()


@pytest.mark.parametrize("bad", [
    b"[" * 200_000, b'{"a":' * 5_000 + b"1" + b"}" * 5_000, b"\xff\xfe\x00", b"null", b"[]",
    b'{"type":"tool_use","timestamp":1,"part":{"state":' + b"[" * 900 + b"]" * 900 + b"}}",
    b'{"timestamp": 1' + b"0" * 5_000 + b"}", b"x" * (17 << 20),
], ids=lambda bad: f"{bad[:12]!r}-{len(bad)}")  # fmt: skip
def test_what_is_no_line_of_the_log_is_passed_over(tmp_path: Path, bad: bytes) -> None:
    native = tmp_path / "native"
    native.write_bytes(line(1) + b"\n" + bad + b"\n" + line(2))
    calls = [event for event in read_log(only(native)).events if event.kind == "tool_call"]
    assert [call.call_id for call in calls] == ["p1", "p2"]


def test_deep_arguments_do_not_end_the_reading(tmp_path: Path) -> None:
    native = tmp_path / "native"
    for depth in range(100, 1000, 30):
        deep: Any = {"command": "ls"}
        for _ in range(depth):
            deep = {"a": deep}
        try:
            written = line(1, input=deep)
        except RecursionError:
            break
        native.write_bytes(written + b"\n" + line(2))
        assert any(event.call_id == "p2" for event in read_log(only(native)).events), depth


def test_half_a_character_does_not_end_the_reading(tmp_path: Path) -> None:
    """JSON can spell one, and UTF-8 has no form for it."""
    native = tmp_path / "native"
    half = "\ud800"
    asked = [{"command": half}, {"command": "ls", half: half}, {"filePath": half, "content": half}]
    lines = [line(n, input=given, output=half) for n, given in enumerate(asked)]
    lines.append(line(9).replace(b'"p9"', b'"\\ud800"').replace(b'"bash"', b'"\\ud800"'))
    native.write_bytes(b"\n".join(lines))
    told = read_log(only(native)).events
    assert len(told) == 3 * len(lines)
    assert all(Event.model_validate_json(event.model_dump_json()) == event for event in told)


def too_long(whole: RawArtifacts, folder: Path, *sources: str) -> RawArtifacts:
    """``whole`` with ``sources`` longer than any real one: with nothing after their end."""
    lines, export = folder / "native.ndjson", folder / "0.out"
    shutil.copy(whole.native, lines)
    shutil.copy(whole.exports["0"], export)
    for path in (folder / source for source in sources):
        with open(path, "a") as out:
            out.truncate((32 << 20) + 1)
    return replace(whole, native=lines, exports={"0": export})


def test_a_log_too_long_for_any_run_is_not_read_and_says_so(tmp_path: Path) -> None:
    """In part it would look like a run in which less was done."""
    whole = raw("every-tool")
    *told, last = ADAPTER.normalize(too_long(whole, tmp_path, "native.ndjson"))
    assert [event.kind for event in told] == [event.kind for event in events("every-tool")]
    assert (last.kind, last.output) == ("error", "OpenCode's lines are too long to be read.")
    assert last.t == told[-1].t

    *told, last = ADAPTER.normalize(too_long(whole, tmp_path, "0.out"))
    assert [event.kind for event in told] == [event.kind for event in alone("every-tool")]
    assert (last.kind, last.output) == ("error", "OpenCode's export is too long to be read.")
    assert measured([*told, last]).wasted_repeats is None, "a subagent's work is missing"

    neither = too_long(whole, tmp_path, "native.ndjson", "0.out")
    assert [event.kind for event in ADAPTER.normalize(neither)] == ["error", "error"]
    assert read_log(neither).used is None
    assert ADAPTER.usage(neither).input_tokens == ADAPTER.usage(whole).input_tokens
    assert ADAPTER.classify_exit(neither, 0).kind == "ok"


def test_a_log_with_more_entries_than_any_run_is_not_read(tmp_path: Path) -> None:
    native = tmp_path / "native"
    native.write_bytes(b"\n".join(line(number) for number in range(20_000)))
    assert len(read_log(only(native)).events) == 40_000 + 20_000
    with open(native, "ab") as out:
        out.write(b"\n" + line(20_000))
    (event,) = read_log(only(native)).events
    assert (event.kind, event.output) == ("error", "OpenCode's log has too many entries.")
    told = measured([event])
    assert (told.steps, told.turns, told.tool_errors, told.ran_tests) == (None, None, None, None)


def test_an_export_with_more_sessions_than_any_run_is_not_read(tmp_path: Path) -> None:
    whole = raw("fix")
    export = tmp_path / "0.out"
    export.write_text("{}" * 1000 + whole.exports["0"].read_text())
    *told, last = read_log(replace(whole, exports={"0": export})).events
    assert [event.kind for event in told] == [event.kind for event in alone("fix")]
    assert last.output == "OpenCode's export is too long to be read."


def test_a_command_is_the_same_whatever_is_said_about_it(tmp_path: Path) -> None:
    native = tmp_path / "native"
    asked = [
        {"command": "ls", "description": "Look"},
        {"command": "ls", "description": "Look again"},
        {"command": "ls", "workdir": "/tmp"},
        {"command": "ls", "timeout": 5},
    ]
    native.write_bytes(b"\n".join(line(n, input=given) for n, given in enumerate(asked)))
    calls = [e for e in read_log(only(native)).events if e.kind == "tool_call"]
    assert [call.input for call in calls[:2]] == ["ls", "ls"]
    assert len({call.input_sha256 for call in calls}) == 3


def test_paths_are_told_from_the_workspace(tmp_path: Path) -> None:
    native = tmp_path / "native"
    paths = [CALC, "toy/calc.py", "/workspace/./toy/../toy/calc.py", "/etc/passwd", "../x"]
    edits = [{"filePath": path, "oldString": "a", "newString": "b"} for path in paths]
    lines = [line(n, input=given).replace(b'"bash"', b'"edit"') for n, given in enumerate(edits)]
    native.write_bytes(b"\n".join(lines))
    changes = [e.edit for e in read_log(only(native)).events if e.kind == "tool_call"]
    assert [change.path for change in changes if change] == [
        "toy/calc.py", "toy/calc.py", "toy/calc.py", "/etc/passwd", "/x"
    ]  # fmt: skip
