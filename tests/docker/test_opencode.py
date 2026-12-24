"""OpenCode itself in the sandbox, with replies from a script: nothing here thinks.

The internet is needed for its download only. It runs without.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.docker.provider import provider
from tests.e2e.model.scripted_model import MODEL
from tryout import spike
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
