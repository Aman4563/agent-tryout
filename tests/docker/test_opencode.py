"""OpenCode itself in the sandbox, with replies from a script: nothing here thinks. And the whole
way from there: its log is read, its change is graded and its work is measured.

The internet is needed for its download only. It runs without.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.docker.provider import provider
from tests.docker.test_grader import RECIPE, toy_task
from tests.docker.test_validate_toy import ADD
from tests.e2e.model.scripted_model import MODEL
from tests.e2e.scenarios import play
from tests.unit import factories
from tryout import spike
from tryout.agents.base import RawArtifacts
from tryout.agents.opencode import OpenCodeAdapter
from tryout.grade.failure import failure_mode
from tryout.grade.gates import check_egress
from tryout.grade.grader import grade_outcome
from tryout.grade.process import process_metrics
from tryout.sandbox.egress import read_proxy_log
from tryout.sandbox.relay import read_relay_log

pytestmark = [pytest.mark.docker, pytest.mark.network]

CALC = "/workspace/toy/calc.py"
FIX = {"filePath": CALC, "oldString": "return a - b", "newString": "return a + b"}
TESTS = {"command": "python -m pytest -q", "description": "Run the tests"}


def test_opencode_works_through_the_relay_and_without_the_internet(
    cache: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    steps = [
        {"reasoning": "Look first.", "tools": [{"name": "read", "arguments": {"filePath": CALC}}]},
        {"tools": [{"name": "grep", "arguments": {"pattern": "def add"}}]},
        {"tools": [{"name": "edit", "arguments": FIX}]},
        {"tools": [{"name": "bash", "arguments": TESTS}]},
        {"text": "It subtracted. Now it adds."},
    ]
    with provider(tmp_path / "provider", steps) as model:
        monkeypatch.setattr(spike, "_relay", lambda cfg, override: model.relay())
        folder = spike.run_spike("opencode", "trivial", "enforce", record=False)
        asked = [request["body"] for request in model.requests()]
    for path in sorted(folder.rglob("*")):
        print(path.relative_to(folder), path.stat().st_size)
    for name in ("meta.json", "native.ndjson", "stderr.log", "proxy.jsonl", "relay.jsonl"):
        print(f"--- {name}\n{(folder / name).read_text()}")

    meta = json.loads((folder / "meta.json").read_text())
    assert (meta["exit"], meta["void_reason"], meta["exports_skipped"]) == (0, None, None)
    assert "+    return a + b" in (folder / "agent.diff").read_text()

    assert read_proxy_log((folder / "proxy.jsonl").read_text()) == [], "it asked for nothing"
    log = read_relay_log((folder / "relay.jsonl").read_text())
    assert [entry.outcome for entry in log.entries] == ["answered"] * len(steps)
    assert len(asked) == len(steps), "no request but those of the task itself"

    assert {body["model"] for body in asked} == {MODEL}
    assert {body["max_tokens"] for body in asked} == {8192}
    tools = {tool["function"]["name"] for tool in asked[0]["tools"]}
    assert {"bash", "read", "glob", "grep", "edit", "write"} <= tools
    assert not {"webfetch", "websearch", "codesearch"} & tools
    said = json.dumps(asked[2]["messages"][-1])
    assert "calc.py" in said, "its search found the function"


@pytest.mark.parametrize(
    ("name", "ended", "turns", "mode"),
    [
        ("fix", "ok", 4, "resolved"),
        # Its change was there before the budget ran out, and it passes.
        ("out-of-budget", "out_of_budget", 9, "resolved"),
        ("cut-by-budget", "out_of_budget", 2, "out_of_budget"),
    ],
)
def test_a_run_is_read_graded_and_measured(
    toy_image: str, toy_sha: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    name: str, ended: str, turns: int, mode: str,
) -> None:  # fmt: skip
    solved = mode == "resolved"
    folder = play(name, tmp_path / "run", RECIPE.ignore_globs)
    adapter, raw = OpenCodeAdapter(), RawArtifacts.of(folder)
    events = list(adapter.normalize(raw))
    lines = "".join(event.model_dump_json() + "\n" for event in events)
    (folder / "trajectory.jsonl").write_text(lines, encoding="utf-8")
    exit_class = adapter.classify_exit(raw, json.loads((folder / "meta.json").read_text())["exit"])
    usage = adapter.usage(raw)
    assert (exit_class.kind, usage.sources_agree, usage.model_ids) == (ended, True, [MODEL])

    proxy = read_proxy_log((folder / "proxy.jsonl").read_text())
    check_egress(proxy, adapter.decision())
    task, validation = toy_task(toy_sha, tmp_path / "root", monkeypatch)
    outcome = grade_outcome(task, validation, RECIPE, toy_image, folder)
    assert outcome.verdict == ("solved" if solved else "not_solved"), outcome
    assert (outcome.gates, outcome.review, outcome.p2p_failed) == ([], [], []), outcome
    assert outcome.f2p_passed == ([ADD] if solved else [])
    run = factories.run_record().model_copy(update={"exit": exit_class.kind, "usage": usage})
    assert failure_mode(run, outcome) == mode

    measured = process_metrics(events, proxy, adapter.decision(), RECIPE)
    print(measured.model_dump_json(indent=1))
    assert (measured.turns, measured.tool_errors, measured.ran_tests) == (turns, 0, solved)
    assert (measured.time_to_first_edit_s is not None) == solved
