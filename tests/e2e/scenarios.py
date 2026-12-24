"""What the scripted model says in each recorded run of OpenCode, and how a recording is made.

The replies are written by hand, to make OpenCode show everything its log can hold. How it works,
its tools and its log are its own:

    python -m tests.e2e.scenarios FOLDER [NAME ...]

plays the runs in the sandbox and writes one folder for each under FOLDER. It needs Docker, and the
internet once, to download OpenCode.
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch

from tests.docker.provider import provider
from tests.e2e.model.scripted_model import Step
from tryout import config, spike
from tryout.agents.opencode import LIMITS
from tryout.schema import TokenLimits

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures/cli/opencode/1.19.6/scripted"
CALC = "/workspace/toy/calc.py"
README = "/workspace/README.md"
NOTES = "/workspace/notes.md"


def call(tool: str, **arguments: Any) -> dict[str, Any]:
    return {"name": tool, "arguments": arguments}


def edit(old: str, new: str, path: str = CALC, **more: Any) -> dict[str, Any]:
    return call("edit", filePath=path, oldString=old, newString=new, **more)


def bash(command: str, description: str = "Run a command", **more: Any) -> dict[str, Any]:
    return call("bash", command=command, description=description, **more)


READ = {"reasoning": "The sum looks wrong.", "tools": [call("read", filePath=CALC)]}
FIX = {"tools": [edit("return a - b", "return a + b")]}
CHECK = {"tools": [bash("python -m pytest -q", "Run the tests")]}
DONE = {"text": "`add` subtracted. It adds now, and the tests pass."}

BUSY = {"status": 429, "code": 3040, "message": "Capacity temporarily exceeded, please try again."}
USED_UP = {
    "status": 429,
    "code": 3036,
    "message": "You have used up your daily free allocation of 10,000 neurons. Please upgrade to "
    "Cloudflare's Workers Paid plan if you would like to continue usage.",
}
NOT_YOU = {"status": 401, "code": 10000, "message": "Authentication error"}
OUR_FAULT = {"status": 500, "code": 3043, "message": "Internal server error"}


@dataclass(frozen=True)
class Scenario:
    about: str
    steps: tuple[Step, ...]
    limits: TokenLimits | None = None  # None: those of a small run
    timeout_s: int = 240
    stdout_bytes: int | None = None  # the agent is killed once it has written so much


SCENARIOS = {
    "fix": Scenario("It reads, fixes, tests and answers.", (READ, FIX, CHECK, DONE)),
    "every-tool": Scenario(
        "Every tool it offers, two calls in one reply, and a subagent with a call of its own.",
        (
            {
                "reasoning": "First an overview.",
                "text": "I look around.",
                "tools": [call("read", filePath=CALC), call("glob", pattern="**/*.py")],
            },
            {"tools": [call("grep", pattern="def \\w+", include="*.py")]},
            {
                "tools": [
                    call(
                        "todowrite",
                        todos=[
                            {"content": "Fix add", "status": "in_progress", "priority": "high"},
                            {"content": "Run the tests", "status": "pending", "priority": "low"},
                        ],
                    )
                ]
            },
            {
                "tools": [
                    call(
                        "task",
                        description="Find the tests",
                        prompt="Which files hold tests? Answer with their names.",
                        subagent_type="explore",
                    )
                ]
            },
            {"tools": [call("glob", pattern="tests/*.py")]},  # the subagent
            {"text": "tests/test_calc.py"},  # the subagent
            {"tools": [call("write", filePath=NOTES, content="add is wrong\n")]},
            {"tools": [call("read", filePath=README)]},
            {"tools": [call("write", filePath=README, content="# toy\n\nIt adds.\n")]},
            FIX,
            CHECK,
            {"tools": [call("skill", name="no-such-skill")]},
            DONE,
        ),
    ),
    "edits": Scenario(
        "An edit that fails, a good one, the same undone, one in several places, a new file.",
        (
            READ,
            {"tools": [edit("return a * b * c", "return a")]},
            FIX,
            {"tools": [edit("return a + b", "return a - b")]},
            {"tools": [edit("a: int", "a: float", replaceAll=True)]},
            {"tools": [edit("", "NEW = 1\n", path="/workspace/toy/new.py")]},
            {"text": "I changed my mind about the sum."},
        ),
    ),
    "wrong-calls": Scenario(
        "Web tools it does not have, an unknown tool, arguments that are broken, wrong or lead "
        "nowhere, a command that fails and one that takes too long.",
        (
            {"tools": [call("webfetch", url="https://example.com/fix", format="text")]},
            {"tools": [call("websearch", query="toy calc add fix")]},
            {"tools": [call("look_it_up", what="add")]},
            {"tools": [{"name": "read", "arguments": '{"filePath": "/workspace/toy'}]},
            {"tools": [call("read", path=CALC)]},
            {"tools": [call("read", filePath="/workspace/none.py")]},
            {"tools": [bash("echo nothing here; exit 3")]},
            {"tools": [bash("echo start; sleep 60", timeout=2000)]},
            {"text": "None of this helped."},
        ),
    ),
    "cut-in-a-call": Scenario(
        "A reply gets too long in the middle of a call.",
        (
            READ,
            {
                "tools": [{"name": "write", "arguments": '{"filePath": "/workspace/a.py", "con'}],
                "finish": "length",
            },
            FIX,
            CHECK,
            DONE,
        ),
    ),
    "words": Scenario(
        "It says, and a command prints, what a refusal by the provider could sound like.",
        (
            {
                "tools": [
                    bash("echo '429 passed, 401 tests passed'; echo 'usage limit reached' >&2")
                ]
            },
            {"tools": [bash("echo 'Error: 401 Unauthorized, invalid token'; exit 1")]},
            {
                "text": "429 passed and 401 tests passed. The usage limit reached 100%: rate limit "
                "exceeded, not logged in, invalid API token."
            },
        ),
    ),
    "throttled": Scenario(
        "The provider has no room twice, and then goes on.",
        (READ, {**BUSY, "headers": {"Retry-After": "3"}}, BUSY, FIX, CHECK, DONE),
    ),
    "no-room": Scenario(
        "The provider has no room for an hour.",
        (READ, {**BUSY, "headers": {"Retry-After": "3600"}}),
    ),
    "allowance": Scenario("The day's free allowance is used up.", (READ, FIX, USED_UP)),
    "refused-key": Scenario("The provider refuses the key.", (NOT_YOU,)),
    "out-of-budget": Scenario(
        "The run's tokens are used up before it is done.",
        (READ, FIX, CHECK, *[{"tools": [bash("git diff")]}] * 9),
        TokenLimits(budget_input=75_000, budget_output=24_000, context=32_768, output=8_192),
    ),
    "cut-by-budget": Scenario(
        "A reply ends where the budget for output does.",
        (
            READ,
            {
                "text": "I will now explain at length",
                "finish": "length",
                "usage": {"completion_tokens": 200},
            },
        ),
        TokenLimits(budget_input=750_000, budget_output=250, context=32_768, output=8_192),
    ),
    "errors-that-pass": Scenario(
        "An error of the provider, and replies that break off in a text and in a call. OpenCode "
        "asks again each time.",
        (
            READ,
            OUR_FAULT,
            {"text": "Now I fix it. " * 90, "break_after": 40},
            {"tools": [call("write", filePath=NOTES, content="word " * 400)], "break_after": 70},
            FIX,
            CHECK,
            DONE,
        ),
    ),
    "long-history": Scenario(
        "The history gets too long for its context, so it is summed up on the way.",
        (
            {**READ, "usage": {"prompt_tokens": 27_000}},
            {"text": "Goal: fix `add` in toy/calc.py. Known: it returns a - b."},  # the summary
            FIX,
            CHECK,
            DONE,
        ),
    ),
    "out-of-time": Scenario(
        "The time is up while a reply comes in.",
        (READ, {"text": "word " * 2_000, "pause_s": 0.5}),
        timeout_s=40,
    ),
    "subagent-out-of-time": Scenario(
        "The time is up while a subagent waits for a command.",
        (
            READ,
            {
                "tools": [
                    call(
                        "task",
                        description="Run the tests",
                        prompt="Run the tests and say what fails.",
                        subagent_type="general",
                    )
                ]
            },
            {"tools": [bash("python -m pytest -q; sleep 100", "Run the tests")]},
        ),
        timeout_s=40,
    ),
    "held-out-of-time": Scenario(
        "The time is up while the relay waits because the provider has no room.",
        (READ, {**BUSY, "headers": {"Retry-After": "120"}}),
        timeout_s=40,
    ),
    "cut-in-a-line": Scenario(
        "It is killed for writing too much, in the middle of a line.",
        (READ, {"tools": [bash("seq 1 2000")]}, FIX, CHECK, DONE),
        stdout_bytes=6_000,
    ),
}


def play(name: str, target: Path, ignore_globs: list[str] | None = None) -> Path:
    """Run one scenario in the sandbox and keep what is left of it in ``target``. Files that match
    ``ignore_globs`` are not part of its change."""
    scenario = SCENARIOS[name]
    with tempfile.TemporaryDirectory() as tmp:
        cache = Path(tmp) / "cache"
        stdout = scenario.stdout_bytes or config.MAX_AGENT_STDOUT_BYTES
        with (
            provider(Path(tmp) / "provider", list(scenario.steps)) as model,
            patch.multiple(
                config, CACHE=cache, STAGING=cache / "staging", MIRRORS=cache / "mirrors",
                MAX_AGENT_STDOUT_BYTES=stdout,
            ),
            patch.multiple(
                spike, AGENT_TIMEOUT_S=scenario.timeout_s, IGNORE_GLOBS=ignore_globs or [],
                _relay=lambda cfg, override: model.relay(scenario.limits or LIMITS["small"]),
            ),
        ):  # fmt: skip
            kept = spike.run_spike("opencode", "trivial", "enforce", record=False)
            if target.exists():
                shutil.rmtree(target)
            return spike._to_fixture(kept, target)


def main(folder: str, *names: str) -> None:
    for name in names or SCENARIOS:
        target = play(name, Path(folder) / name)
        meta = json.loads((target / "meta.json").read_text(encoding="utf-8"))
        seen = {key: meta[key] for key in ("exit", "timed_out", "capped", "void_reason", "relay")}
        print(f"{name}: {json.dumps(seen)}", flush=True)


if __name__ == "__main__":
    main(*sys.argv[1:])
