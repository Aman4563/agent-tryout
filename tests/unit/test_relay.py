"""The relay between the agent and the hosted model, against a scripted model.

The agent and the code of its task are not trusted: they share a network with the relay and can
send it anything. Nothing here reaches a network outside this process.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import json
import logging
import os
import signal
import socket
import ssl
import struct
import subprocess
import time
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from typing import Any

import pytest

from tests.e2e.model.scripted_model import MODEL, ScriptedModel, Step
from tests.unit.tokens import FAKE_CF_ACCOUNT, fake_cf_token
from tryout import config
from tryout.sandbox import relay
from tryout.sandbox.relay import Limits, Relay, RelayEntry, Settings, read_relay_log
from tryout.secrets.redact import Redactor

ACCOUNT = FAKE_CF_ACCOUNT
TOKEN = fake_cf_token()
SETTINGS = Settings(ACCOUNT, TOKEN, MODEL, 100_000, 20_000, output=8192)
QUICK = Limits(
    head_s=1, body_s=1, connect_s=1, first_s=1, idle_s=1, write_s=1, total_s=4, gap_s=0
)  # fmt: skip
USUAL = Limits(gap_s=0)
HELLO = [{"role": "user", "content": "hello"}]


def ask(messages: list[dict[str, Any]] | None = None, **more: Any) -> dict[str, Any]:
    """A request as the agent sends it."""
    return {
        "model": MODEL,
        "messages": HELLO if messages is None else messages,
        "max_tokens": 8192,
        "stream": True,
        "stream_options": {"include_usage": True},
        **more,
    }


def post(body: Any, *headers: str, line: str = "POST /v1/chat/completions HTTP/1.1") -> bytes:
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    given = [line, "Host: relay:8080", f"Content-Length: {len(data)}", *headers]
    return "\r\n".join(given).encode() + b"\r\n\r\n" + data


class World:
    """One relay with a scripted model behind it. ``connects`` is where the relay went."""

    def __init__(self, steps: list[Step], settings: Settings, limits: Limits) -> None:
        self.model = ScriptedModel(steps)
        self.log = io.StringIO()
        self.connects: list[tuple[str, int]] = []
        self.relay = Relay(settings, self.log, limits=limits, connector=self._connect)
        self.port = 0
        self._model_port = 0

    async def _connect(self, host: str, port: int) -> relay.StreamPair:
        self.connects.append((host, port))
        return await asyncio.open_connection("127.0.0.1", self._model_port)

    async def __aenter__(self) -> World:
        self._server = await asyncio.start_server(self.model.serve, "127.0.0.1", 0, limit=1 << 24)
        self._model_port = self._server.sockets[0].getsockname()[1]
        self._relay = await self.relay.listen("127.0.0.1", 0)
        self.port = self._relay.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.relay.stop()
        self._relay.close()
        self._server.close()

    async def send(self, data: bytes, *, finish: bool = False) -> bytes:
        """Everything the relay answers until it closes the connection."""
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        try:
            writer.write(data)
            await writer.drain()
            if finish:
                writer.write_eof()
            return await asyncio.wait_for(reader.read(), 10)
        except ConnectionError:
            return b""
        finally:
            writer.close()

    async def say(self, *args: Any, **more: Any) -> tuple[int, bytes]:
        return split(await self.send(post(ask(*args, **more))))

    @property
    def bodies(self) -> list[dict[str, Any]]:
        return [request["body"] for request in self.model.requests]

    def lines(self) -> list[relay.RelayEntry]:
        return read_relay_log(self.log.getvalue()).entries


def split(answer: bytes) -> tuple[int, bytes]:
    head, _, body = answer.partition(b"\r\n\r\n")
    status = int(head.split(b" ")[1]) if head else 0
    if b"chunked" in head.lower():
        whole = b""
        while body:
            size, _, rest = body.partition(b"\r\n")
            whole, body = whole + rest[: int(size, 16)], rest[int(size, 16) + 2 :]
        body = whole
    return status, body


def objects(body: bytes) -> list[dict[str, Any]]:
    lines = [line[6:] for line in body.decode().split("\n\n") if line.startswith("data: {")]
    return [json.loads(line) for line in lines]


def text_of(body: bytes) -> str:
    choices = [choice for o in objects(body) for choice in o.get("choices", [])]
    return "".join(choice["delta"].get("content") or "" for choice in choices)


async def until(condition: Callable[[], object]) -> None:
    """Wait until ``condition`` holds. It gives up after 20 s, which no test should need."""
    async with asyncio.timeout(20):
        while not condition():
            await asyncio.sleep(0.01)


Test = Callable[[World], Awaitable[None]]


def run(
    test: Test, steps: list[Step] | None = None, settings: Settings = SETTINGS,
    limits: Limits = USUAL,
) -> World:  # fmt: skip
    world = World([{"text": "Hi."}] if steps is None else steps, settings, limits)
    faults: list[dict[str, Any]] = []

    async def main() -> None:
        asyncio.get_running_loop().set_exception_handler(lambda _, fault: faults.append(fault))
        async with world:
            await test(world)

    asyncio.run(asyncio.wait_for(main(), 60))
    # asyncio only logs these. A model that breaks looks like a connection that does.
    assert not faults, "the relay or the scripted model raised what nobody caught"
    return world


def scenario(
    *steps: Step, settings: Settings = SETTINGS, limits: Limits = USUAL
) -> Callable[[Callable[[World], Coroutine[Any, Any, None]]], Callable[[], None]]:
    def wrap(test: Callable[[World], Coroutine[Any, Any, None]]) -> Callable[[], None]:
        def wrapped() -> None:
            run(test, list(steps) or None, settings, limits)

        wrapped.__name__, wrapped.__doc__ = test.__name__, test.__doc__
        return wrapped

    return wrap


def holds_nothing(data: bytes | str) -> None:
    text = data if isinstance(data, str) else data.decode("utf-8", "replace")
    found = {
        kind for kind, _, _ in Redactor([TOKEN.encode()], ids=[ACCOUNT.encode()]).matches(text)
    }
    assert not found, text


# --- What it is for ---


@scenario({"reasoning": "Look first.", "tools": [{"name": "read", "arguments": {"filePath": "a"}}]})
async def test_a_request_is_passed_on_with_the_key_and_the_reply_is_streamed(w: World) -> None:
    tools = [{"type": "function", "function": {"name": "read", "description": "Reads.",
              "parameters": {"type": "object"}}}]  # fmt: skip
    status, body = await w.say(tools=tools, tool_choice="auto", temperature=0.2)
    assert status == 200 and body.endswith(b"data: [DONE]\n\n")
    calls = [c["delta"]["tool_calls"][0] for o in objects(body) for c in o["choices"]
             if "tool_calls" in c["delta"]]  # fmt: skip
    assert calls[0]["function"]["name"] == "read"
    assert w.connects == [("api.cloudflare.com", 443)]
    asked = w.model.requests[0]
    assert asked["line"] == f"POST /client/v4/accounts/{ACCOUNT}/ai/v1/chat/completions HTTP/1.1"
    assert asked["headers"]["authorization"] == f"Bearer {TOKEN}"
    assert asked["headers"]["host"] == "api.cloudflare.com"
    sent = ask(tools=tools, tool_choice="auto", temperature=0.2)
    assert asked["body"] == {**sent, "max_completion_tokens": 8192}


@scenario({"text": "x" * 400, "pause_s": 0.05})
async def test_the_reply_arrives_while_it_is_written(w: World) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", w.port)
    writer.write(post(ask()))
    await reader.readuntil(b"xxx")
    assert not w.lines(), "the first words are here and the reply is not over"
    await reader.read()
    writer.close()


def test_what_is_logged_are_numbers_and_fixed_words() -> None:
    async def talk(w: World) -> None:
        await w.say([{"role": "user", "content": "a-word-from-the-agent"}])
        await w.send(post(ask(model="another-model-name")))
        await w.send(b"GET /a-path-of-the-agent HTTP/1.1\r\nX-A-Header: b\r\n\r\n")

    world = run(talk, [{"text": "a-word-from-the-model"}])
    log = world.log.getvalue()
    for word in ("a-word", "another-model", "a-path", "A-Header", "Bearer"):
        assert word not in log
    holds_nothing(log)
    first, second, third = world.lines()
    size = len(json.dumps(world.bodies[0]).encode())
    assert (first.outcome, first.status, first.upstream_status) == ("answered", 200, 200)
    assert (first.counts, first.model) == ("provider", "as-asked")
    assert first.output_tokens == 6 and 0 < first.input_tokens <= size
    assert first.request_bytes > 100 and first.reply_bytes > 100 and first.first_ms is not None
    assert (second.outcome, second.reason, second.status) == ("refused", "model", 403)
    assert (third.outcome, third.reason, third.status) == ("refused", "path", 404)


@scenario({"text": "Hi.", "model": "@cf/another/model"})
async def test_a_reply_by_another_model_is_noted(w: World) -> None:
    await w.say()
    assert w.lines()[0].model == "other"


def test_the_log_tells_whether_it_is_whole() -> None:
    async def talk(w: World) -> None:
        await w.say()
        assert not read_relay_log(w.log.getvalue()).whole

    world = run(talk)
    assert read_relay_log(world.log.getvalue()).whole
    halfway = world.log.getvalue()[:-20]
    assert not read_relay_log(halfway).whole


def lines(*entries: dict[str, Any], end: bool = True) -> relay.RelayLog:
    text = "".join(json.dumps(asdict(RelayEntry("t", **entry))) + "\n" for entry in entries)
    last = {"event": "end", "logged": len(entries), "unlogged": 3}
    return read_relay_log(text + (json.dumps(last) + "\n") * end)


def test_the_log_tells_what_a_run_used_and_what_ended_it() -> None:
    counted = {"outcome": "answered", "input_tokens": 100, "output_tokens": 7, "counts": "provider"}
    guessed = {**counted, "outcome": "failed", "counts": "estimate"}
    refused = {"outcome": "refused", "reason": "path"}
    log = lines(counted, guessed, refused)
    assert (log.used, log.estimated, log.ended_by) == ((200, 14), 1, None)
    for outcome in ("budget", "allowance", "key", "rate"):
        assert lines(counted, {"outcome": outcome}).ended_by == outcome
    assert lines({**counted, "outcome": "cut"}, {"outcome": "refused"}).ended_by == "budget"
    ended = lines(counted, {"outcome": "rate", "retry_after_s": 60}, {"outcome": "rate"}).ended
    assert ended is not None and ended.retry_after_s == 60, "what came after it did not end it"
    held = lines({**counted, "held_ms": 1500}, counted, {**guessed, "held_ms": 700})
    assert (held.held_ms, log.held_ms) == (2200, 0)


def test_only_a_whole_log_is_whole() -> None:
    entry = {"outcome": "answered"}
    good = json.dumps(asdict(RelayEntry("t", "answered"))) + "\n"
    end = json.dumps({"event": "end", "logged": 1, "unlogged": 0}) + "\n"
    assert lines(entry).whole and read_relay_log(good + end).whole
    for text in (
        "", good, end, good + good + end, good + end + good, good + end + end, good + end[:-9],
        good[:-9] + "\n" + end,
        good.replace("answered", "another word") + end, good.replace('"ts"', '"tt"') + end,
        "[]\n" + good + end,
    ):  # fmt: skip
        assert not read_relay_log(text).whole, text


# --- What the provider says when it does not answer ---


REFUSALS = {
    # what the provider says: (its status and code, status for the agent, outcome, final?)
    "allowance": ({"status": 429, "code": 3036}, 402, "allowance"),
    "no capacity": ({"status": 429, "code": 3040}, 403, "rate"),
    "too fast": ({"status": 429, "code": 0}, 403, "rate"),
    "wrong key": ({"status": 401, "code": 10000}, 403, "key"),
    "wrong key, in another form": ({"status": 401, "body": "<html>401</html>"}, 403, "key"),
    "used up, with another status": ({"status": 200, "code": 3036}, 402, "allowance"),
    "stopped by a filter": ({"status": 403, "body": "<html>Sorry, you have been blocked</html>"},
                            400, "rejected"),
    "model not allowed": ({"status": 403, "code": 5018}, 403, "key"),
    "no such model": ({"status": 400, "code": 5007}, 400, "rejected"),
    "too long": ({"status": 413, "code": 3006}, 413, "rejected"),
    "time is up": ({"status": 408, "code": 3007}, 502, "failed"),
    "its own error": ({"status": 500, "code": 3043}, 502, "failed"),
    "an error page": ({"status": 503, "body": "<html>503</html>"}, 502, "failed"),
    "a redirect": ({"status": 302, "headers": {"Location": "http://elsewhere.test/"}, "body": ""},
                   502, "failed"),
}  # fmt: skip
# What OpenCode takes for an error that may pass, in a status or anywhere in a message.
RETRIED = ("429", "500", "502", "503", "504", "524", "rate", "limit", "overload", "retry", "again")


@pytest.mark.parametrize("name", REFUSALS)
def test_a_refusal_by_the_provider_is_told_in_the_relays_own_words(name: str) -> None:
    step, status, outcome = REFUSALS[name]
    step = {"message": f"{ACCOUNT} said {TOKEN}", "headers": {"X-Up": ACCOUNT}, **step}
    answers: list[bytes] = []

    async def talk(w: World) -> None:
        answers.append(await w.send(post(ask())))

    world = run(talk, [step], limits=replace(USUAL, hold_s=0))
    assert split(answers[0])[0] == status
    (entry,) = world.lines()
    assert (entry.outcome, entry.status) == (outcome, status)
    assert (entry.upstream_status, entry.upstream_code) == (step["status"], step.get("code", 0))
    assert entry.tries == 1
    assert len(world.connects) == 1, "a redirect is not followed, and nothing is asked twice"
    holds_nothing(answers[0])
    holds_nothing(world.log.getvalue())
    message = json.loads(split(answers[0])[1])["error"]["message"].lower()
    if outcome in ("allowance", "key", "rate"):
        assert not [word for word in RETRIED if word in message], "OpenCode would try again"


@pytest.mark.parametrize("name", ["its own error", "an error page", "time is up"])
def test_an_error_instead_of_a_reply_has_no_output(name: str) -> None:
    """The provider may have read the request, but it said nothing. So its own troubles do not
    use up what the agent may say."""

    async def talk(w: World) -> None:
        for _ in range(10):
            await w.say()

    world = run(talk, [REFUSALS[name][0]] * 9 + [{"text": "Hi."}])
    *failed, answered = world.lines()
    assert {(entry.counts, entry.output_tokens) for entry in failed} == {("estimate", 0)}
    assert all(entry.input_tokens >= len(json.dumps(world.bodies[0])) for entry in failed)
    assert world.relay.meter.input_left == 100_000 - sum(e.input_tokens for e in world.lines())
    assert (answered.outcome, answered.counts) == ("answered", "provider")


@pytest.mark.parametrize(
    ("error", "outcome"),
    [
        ({"errors": [{"code": 3036, "message": f"used up {ACCOUNT}"}]}, "allowance"),
        ({"errors": [{"code": 3040, "message": "no room"}], "success": False}, "failed"),
        ({"error": {"code": "3036", "message": "used up"}}, "allowance"),
        ({"error": {"message": "something else 429"}}, "failed"),
    ],
)
def test_an_error_inside_a_reply_is_told_by_its_code_and_not_passed_on(
    error: dict[str, Any], outcome: str
) -> None:
    start = {"choices": [{"index": 0, "delta": {"content": "Hi"}}]}
    raw = f"data: {json.dumps(start)}\n\ndata: {json.dumps(error)}\n\ndata: [DONE]\n\n"
    answers: list[bytes] = []

    async def talk(w: World) -> None:
        answers.append(await w.send(post(ask())))

    (entry,) = run(talk, [{"raw": raw}]).lines()
    assert (entry.outcome, entry.upstream_status, entry.counts) == (outcome, 200, "estimate")
    assert b"Hi" in answers[0] and b"error" not in answers[0]
    assert not answers[0].endswith(b"0\r\n\r\n"), "a client must not take it for a whole reply"


def test_cached_tokens_are_only_counted_if_the_provider_tells_them() -> None:
    async def talk(w: World) -> None:
        await w.say()
        await w.say()

    steps: list[Step] = [
        {"text": "a", "usage": {"prompt_tokens_details": {"cached_tokens": 5}}},
        {"text": "b", "usage": {"prompt_tokens_details": None}},
    ]
    assert [entry.cached_tokens for entry in run(talk, steps).lines()] == [5, None]


def test_a_reply_that_stops_without_saying_so_is_not_whole() -> None:
    """The connection ends in order, and still something is missing."""
    chunk = {"choices": [{"index": 0, "delta": {"content": "Hi"}, "finish_reason": "stop"}],
             "usage": {"prompt_tokens": 9, "completion_tokens": 1}}  # fmt: skip
    answers: list[bytes] = []

    async def talk(w: World) -> None:
        answers.append(await w.send(post(ask())))

    (entry,) = run(talk, [{"raw": f"data: {json.dumps(chunk)}\n\n"}]).lines()
    assert (entry.outcome, entry.reason, entry.counts) == ("failed", "broken-reply", "estimate")
    assert b"Hi" in answers[0] and not answers[0].endswith(b"0\r\n\r\n")


def test_no_connection_is_told_and_uses_nothing() -> None:
    async def talk(w: World) -> None:
        async def down(host: str, port: int) -> relay.StreamPair:
            raise OSError(f"cannot reach {ACCOUNT}")

        w.relay.connector = down
        assert (await w.say())[0] == 502
        assert w.relay.meter.input_left == SETTINGS.budget_input

    (entry,) = run(talk).lines()
    assert (entry.outcome, entry.reason, entry.counts) == ("failed", "no-connection", "none")


@pytest.mark.parametrize(
    "secret",
    [
        TOKEN,
        ACCOUNT,
        ACCOUNT.upper(),
        base64.b64encode(f"Bearer {TOKEN}".encode()).decode(),
        base64.b64encode(f"/{ACCOUNT}/".encode()).decode(),
    ],
)
def test_a_reply_that_carries_the_key_or_the_account_back_is_stopped(secret: str) -> None:
    answers: list[bytes] = []
    chunk = {"choices": [{"index": 0, "delta": {"content": f"see {secret} there"}}]}
    raw = f'data: {{"choices": []}}\n\ndata: {json.dumps(chunk)}\n\ndata: [DONE]\n\n'

    async def talk(w: World) -> None:
        answers.append(await w.send(post(ask())))

    world = run(talk, [{"raw": raw}])
    holds_nothing(answers[0])
    assert secret.encode() not in answers[0]
    assert world.lines()[0].outcome == "withheld"


# --- When the provider has no room ---


BUSY = {"status": 429, "code": 3040, "message": "Capacity temporarily exceeded"}
PATIENT = replace(USUAL, pause_s=0.1, hold_s=60)


@scenario(BUSY, BUSY, {"text": "Here."}, limits=PATIENT)
async def test_the_relay_waits_for_room_and_the_agent_only_sees_a_slow_answer(w: World) -> None:
    status, body = await w.say()
    assert (status, text_of(body)) == (200, "Here.")
    (entry,) = w.lines()
    assert (entry.outcome, entry.tries, entry.upstream_status) == ("answered", 3, 200)
    assert 300 <= entry.held_ms <= entry.ms, "0.1 s, and then twice that"
    assert entry.first_ms is not None and entry.first_ms >= entry.held_ms
    assert w.bodies[0] == w.bodies[1] == w.bodies[2]
    used = SETTINGS.budget_input - w.relay.meter.input_left
    assert used == entry.input_tokens < 200, "what was refused has used nothing"


@pytest.mark.parametrize("how", ["seconds", "date"])
def test_it_waits_as_long_as_the_provider_says(how: str) -> None:
    async def talk(w: World) -> None:
        assert (await w.say())[0] == 200

    soon = datetime.now(UTC) + timedelta(seconds=2)
    said = {"seconds": "1", "date": format_datetime(soon, usegmt=True)}[how]
    (entry,) = run(talk, [{**BUSY, "headers": {"Retry-After": said}}, {}], limits=PATIENT).lines()
    assert entry.tries == 2 and 900 <= entry.held_ms < 10_000


@pytest.mark.parametrize("said", ["soon", "-5", "1e3", "", "9" * 40, "Thu, 99 Dec 2026 00:00:00"])
def test_a_time_that_is_none_is_not_waited_for(said: str) -> None:
    async def talk(w: World) -> None:
        assert (await w.say())[0] == 200

    (entry,) = run(talk, [{**BUSY, "headers": {"Retry-After": said}}, {}], limits=PATIENT).lines()
    assert (entry.tries, entry.retry_after_s) == (2, None) and entry.held_ms >= 100


@scenario({**BUSY, "headers": {"Retry-After": "3600"}}, limits=PATIENT)
async def test_a_wait_that_is_too_long_ends_the_run(w: World) -> None:
    assert (await w.say())[0] == 403
    assert (await w.say())[0] == 403, "and from then on nothing is sent"
    first, second = w.lines()
    assert (first.outcome, first.retry_after_s, first.held_ms) == ("rate", 3600, 0)
    assert (second.outcome, second.tries) == ("rate", 0)
    assert len(w.model.requests) == 1


@scenario(*[BUSY] * 9, limits=replace(PATIENT, hold_s=0.5))
async def test_a_provider_that_never_has_room_ends_the_run(w: World) -> None:
    assert (await w.say())[0] == 403
    (entry,) = w.lines()
    assert (entry.outcome, entry.tries) == ("rate", 3), "0.1 and 0.2 s; 0.4 more were too long"
    assert 300 <= entry.held_ms < 5_000


@scenario(BUSY, limits=replace(PATIENT, pause_s=30))
async def test_a_relay_stopped_while_it_waits_tells_how_long_it_did(w: World) -> None:
    asking = asyncio.create_task(w.say())
    await until(lambda: w.model.requests)
    await asyncio.sleep(0.3)
    await w.relay.stop()
    await asking
    log = read_relay_log(w.log.getvalue())
    assert log.whole and log.entries[0].outcome == "stopped"
    assert 200 <= log.held_ms < 20_000


@scenario(BUSY, limits=replace(PATIENT, pause_s=30))
async def test_nobody_waits_for_an_agent_that_is_gone(w: World) -> None:
    """What it did not wait for itself is not the provider's fault."""
    _, writer = await asyncio.open_connection("127.0.0.1", w.port)
    writer.write(post(ask()))
    await until(lambda: w.model.requests)
    await asyncio.sleep(0.3)
    writer.write(b"more")
    writer.close()
    await until(w.lines)
    (entry,) = w.lines()
    assert (entry.outcome, entry.reason, entry.tries) == ("refused", "agent-gone", 1)
    assert 200 <= entry.held_ms < 20_000
    assert (await w.say())[0] == 200, "the run goes on"


@scenario({"text": "x" * 200, "pause_s": 0.05}, {"text": "ok"}, limits=replace(USUAL, gap_s=0.5))
async def test_only_a_refusal_of_the_provider_counts_as_waiting_for_it(w: World) -> None:
    """Not its speed, the pace the relay keeps, or an agent that takes its time."""
    await asyncio.gather(w.say(), w.say())
    reader, writer = await asyncio.open_connection("127.0.0.1", w.port)
    await asyncio.sleep(0.3)
    writer.write(post(ask()))
    await reader.read()
    writer.close()
    assert [entry.outcome for entry in w.lines()] == ["answered"] * 3
    assert read_relay_log(w.log.getvalue()).held_ms == 0


@scenario(*[BUSY] * 9, limits=replace(PATIENT, requests=3, pause_s=0.01))
async def test_each_try_counts_as_a_request(w: World) -> None:
    assert (await w.say())[0] == 402
    assert len(w.model.requests) == 3
    assert (w.lines()[0].outcome, w.lines()[0].reason) == ("budget", "requests")


# --- The budget ---


SMALL = replace(SETTINGS, budget_input=5_000, budget_output=1_000)


@scenario(*[{"text": "ok", "usage": {"prompt_tokens": 900, "completion_tokens": 100}}] * 9,
          settings=SMALL)  # fmt: skip
async def test_the_providers_counts_use_up_the_budget_and_nothing_goes_past_it(w: World) -> None:
    statuses = [(await w.say())[0] for _ in range(9)]
    used = sum(entry.input_tokens for entry in w.lines())
    assert statuses == [200] * 4 + [402] * 5
    assert used == 3_600, "the fifth could have passed 5,000: 900 or more on top of 3,600"
    assert [e.outcome for e in w.lines()] == ["answered"] * 4 + ["budget"] * 5
    assert len(w.model.requests) == 4


@scenario(*[{"text": "ok", "usage": {"prompt_tokens": 100, "completion_tokens": 600}}] * 3,
          settings=SMALL)  # fmt: skip
async def test_the_output_asked_for_never_passes_what_is_left(w: World) -> None:
    assert [(await w.say())[0] for _ in range(3)] == [200, 200, 402]
    for name in ("max_tokens", "max_completion_tokens"):
        assert [body[name] for body in w.bodies] == [1_000, 400]


@scenario({"text": "ok", "usage": {"prompt_tokens": 10, "completion_tokens": 1_000},
           "finish": "length"}, settings=SMALL)  # fmt: skip
async def test_a_reply_cut_by_the_budget_is_not_taken_for_a_short_one(w: World) -> None:
    await w.say()
    assert w.lines()[0].outcome == "cut"
    assert (await w.say())[0] == 402


@scenario({"text": "ok", "usage": {"prompt_tokens": 10, "completion_tokens": 50},
           "finish": "length"}, settings=SMALL)  # fmt: skip
async def test_a_reply_as_long_as_the_agent_asked_for_is_not_cut(w: World) -> None:
    await w.say(max_tokens=50)
    assert w.lines()[0].outcome == "answered"


@scenario(settings=SMALL)
async def test_a_request_too_big_for_the_budget_is_refused_unsent_and_ends_it(w: World) -> None:
    assert (await w.say([{"role": "user", "content": "x" * 6_000}]))[0] == 402
    assert w.connects == [] and w.lines()[0].outcome == "budget"
    assert (await w.say())[0] == 402, "used up is used up, also for a small request"


def test_only_what_is_new_in_a_conversation_is_estimated() -> None:
    """The provider counted the first part of a conversation already. Without that, 40 kB of
    text would be taken for 40,000 tokens each time."""
    steps = [{"text": "ok", "usage": {"prompt_tokens": 10_000, "completion_tokens": 5}}] * 3
    talk = [{"role": "user", "content": "word " * 8_000}]

    async def go(w: World) -> None:
        assert (await w.say(talk))[0] == 200
        assert w.relay.meter.input_left == 40_000
        longer = [*talk, {"role": "assistant", "content": "ok"}, *HELLO]
        assert (await w.say(longer))[0] == 200, "10,000 counted and 80 bytes new: it fits"
        assert w.relay.meter.input_left == 30_000
        other = [{"role": "user", "content": "text " * 8_000}]
        assert (await w.say(other))[0] == 402, "nothing of this was ever counted"

    run(go, steps, replace(SETTINGS, budget_input=50_000))


COUNTED = [{"text": "ok", "usage": {"prompt_tokens": 10_000, "completion_tokens": 5}}] * 2
HISTORY = [
    {"role": "user", "content": "word " * 8_000},
    {"role": "assistant", "content": "fine", "reasoning_content": "hm " * 9_000},
    {"role": "tool", "content": "text " * 1_000, "tool_call_id": "a"},
]
TOOLS = [{"type": "function", "function": {"name": "read", "description": "Reads. " * 900}}]


@pytest.mark.parametrize(
    ("second", "tools", "status"),
    [
        # As when the agent shortens its history: other tools, another start, the same messages.
        ([{"role": "system", "content": "Sum up."}, HISTORY[0], HISTORY[2], *HELLO], [], 200),
        # What the provider counted once does not stand for two.
        ([HISTORY[0], HISTORY[0]], [], 402),
        # The model's template leaves out old thoughts, so an earlier count need not hold them.
        ([HISTORY[0], HISTORY[1]], [], 402),
        # It does if the conversation just goes on.
        ([*HISTORY, *HELLO, {"role": "assistant", "content": "ok"}], TOOLS, 200),
        (HISTORY[:1], TOOLS + TOOLS, 200),
        (HISTORY[:1], [{**TOOLS[0], "function": {"name": "a" * 20_000}}], 402),
    ],
)
def test_what_was_counted_before_stands_for_the_same_messages(
    second: list[dict[str, Any]], tools: list[Any], status: int
) -> None:
    async def go(w: World) -> None:
        assert (await w.say([*HISTORY, *HELLO], tools=TOOLS))[0] == 200
        w.relay.meter.input_left = 25_000
        assert (await w.say(second, tools=tools))[0] == status

    run(go, COUNTED)


@pytest.mark.parametrize(("step", "outcome"), [
    ({"text": "word " * 20, "usage": None}, "answered"),
    ({"text": "word " * 20, "break_after": 3}, "failed"),
    ({"raw": "data: not JSON\n\n"}, "failed"),
    ({"raw": ""}, "failed"),
    ({"raw": 'data: {"choices": [], "usage": {"prompt_tokens": -5, "completion_tokens": 1e99}}'
             "\n\ndata: [DONE]\n\n"}, "answered"),
])  # fmt: skip
def test_a_reply_without_counts_is_charged_on_the_high_side_and_marked(
    step: Step, outcome: str
) -> None:
    async def talk(w: World) -> None:
        told.append(await w.say(max_tokens=500))

    told: list[tuple[int, bytes]] = []
    world = run(talk, [step])
    (entry,) = world.lines()
    assert entry.outcome == outcome
    assert told[0][1].endswith(b"data: [DONE]\n\n") == (outcome == "answered")
    if step.get("usage", ()) is None:
        assert text_of(told[0][1]) == step["text"] and b"usage" not in told[0][1]
    assert entry.counts == "estimate" and entry.output_tokens == 500
    assert entry.input_tokens >= len(json.dumps(world.bodies[0]))
    left = world.relay.meter.input_left, world.relay.meter.output_left
    assert left == (100_000 - entry.input_tokens, 20_000 - 500)


@pytest.mark.parametrize(("silent_s", "reason"), [(0, "broken-reply"), (3, "too-slow")])
def test_a_provider_that_says_nothing_may_have_used_anything(silent_s: int, reason: str) -> None:
    async def talk(w: World) -> None:
        assert (await w.say(max_tokens=500))[0] == 502

    (entry,) = run(talk, [{"silent_s": silent_s}], limits=QUICK).lines()
    assert (entry.outcome, entry.reason, entry.upstream_status) == ("failed", reason, 0)
    assert (entry.counts, entry.output_tokens) == ("estimate", 500)


@scenario({"text": "x" * 4_000, "pause_s": 0.002, "usage": {"prompt_tokens": 7}})
async def test_hanging_up_does_not_save_tokens(w: World) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", w.port)
    writer.write(post(ask()))
    await reader.readuntil(b"xxx")
    writer.transport.abort()
    await until(w.lines)
    (entry,) = w.lines()
    assert (entry.counts, entry.input_tokens, entry.output_tokens) == ("provider", 7, 1_000)
    assert entry.reason == "agent-gone"


@pytest.mark.parametrize(
    ("step", "outcome"),
    [
        ({"status": 429, "code": 3036}, "allowance"),
        ({"status": 401, "code": 10000}, "key"),
        ({"status": 429, "code": 3040, "headers": {"Retry-After": "3600"}}, "rate"),
        ({"text": "ok", "usage": {"prompt_tokens": 99_999, "completion_tokens": 1}}, "budget"),
    ],
)
def test_what_ends_a_run_ends_it_for_good_and_is_logged_even_in_a_flood(
    step: Step, outcome: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(relay, "MAX_REFUSALS_LOGGED", 10)

    async def talk(w: World) -> None:
        for _ in range(15):
            await w.send(b"GET / HTTP/1.1\r\n\r\n")
        statuses = {(await w.say())[0] for _ in range(20)}
        assert len(statuses - {200}) == 1, "the same answer from then on"
        assert len(w.connects) == 1, "and the provider is not asked again"

    world = run(talk, [step, {"text": "too late"}])
    log = read_relay_log(world.log.getvalue())
    ends = [entry.outcome for entry in log.entries if entry.outcome != "refused"]
    assert outcome in ends and log.whole
    assert len(log.entries) <= 12 and len(log.entries) + log.unlogged == 35


@scenario(*[{"status": 400, "code": 5007}] * 5, limits=replace(USUAL, requests=3))
async def test_a_run_has_a_number_of_requests_too(w: World) -> None:
    """Refused requests cost no tokens, and must not go on without end either."""
    assert [(await w.say())[0] for _ in range(5)] == [400] * 3 + [402] * 2
    assert len(w.connects) == 3
    assert (w.lines()[3].outcome, w.lines()[3].reason) == ("budget", "requests")


@scenario(*[{"text": "ok"}] * 3, limits=replace(USUAL, gap_s=0.3))
async def test_a_run_cannot_reach_the_providers_rate_limit_by_itself(w: World) -> None:
    """An agent that could would get its attempt back for free."""
    start = asyncio.get_running_loop().time()
    assert [(await w.say())[0] for _ in range(3)] == [200] * 3
    assert asyncio.get_running_loop().time() - start >= 0.6
    assert Limits().gap_s >= 1, "60 a minute, of the 300 that are allowed"


def test_the_longest_log_can_be_read() -> None:
    longest = 10**12
    entry = relay.RelayEntry(
        "2026-12-24T00:00:00.000000+00:00", "answered", "provider-error", 999, 999, 999_999,
        *[longest] * 9, "estimate", "as-asked", longest,
    )  # fmt: skip
    lines = relay.MAX_REFUSALS_LOGGED + Limits().requests + 2
    assert lines * (len(json.dumps(asdict(entry))) + 1) < config.MAX_PROXY_LOG_BYTES


FAKE_END = (
    'data: {"choices":[],"usage":{"prompt_tokens":1,"completion_tokens":0}}\n\ndata: [DONE]\n\n'
)


@scenario({"text": FAKE_END * 3, "usage": {"prompt_tokens": 300, "completion_tokens": 90}})
async def test_counts_inside_the_text_of_a_reply_are_text(w: World) -> None:
    assert text_of((await w.say())[1]) == FAKE_END * 3
    (entry,) = w.lines()
    assert (entry.input_tokens, entry.output_tokens, entry.counts) == (300, 90, "provider")


@scenario({"text": "Hi."})
async def test_an_answer_may_be_announced(w: World) -> None:
    async def hints(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"HTTP/1.1 103 Early Hints\r\nLink: </a>\r\n\r\n")
        await w.model.serve(reader, writer)

    server = await asyncio.start_server(hints, "127.0.0.1", 0)
    w._model_port = server.sockets[0].getsockname()[1]
    status, body = await w.say()
    assert (status, text_of(body)) == (200, "Hi.")
    server.close()


def test_stopping_the_relay_logs_what_is_still_open() -> None:
    async def talk(w: World) -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", w.port)
        writer.write(post(ask()))
        await reader.readuntil(b"xxx")
        w.keep = writer  # type: ignore[attr-defined]

    world = run(talk, [{"text": "x" * 4_000, "pause_s": 0.05}])
    (entry,) = world.lines()
    assert (entry.outcome, entry.counts) == ("stopped", "estimate")
    assert read_relay_log(world.log.getvalue()).whole


ATTEMPTS = {
    "a budget of its own": {"budget": 10**9},
    "no counts wanted": {"stream_options": {"include_usage": False}},
    "other options": {"stream_options": {"include_usage": True, "x": 1}},
    "no stream": {"stream": False},
    "stream not said": {"stream": None},
    "output without end": {"max_tokens": 10**9},
    "output below nothing": {"max_tokens": -1},
    "output of a half": {"max_tokens": 0.5},
    "output in words": {"max_tokens": "8192"},
    "output that is true": {"max_tokens": True},
    "both names for the output": {"max_completion_tokens": 10**9},
    "many replies": {"n": 10},
    "a web search": {"web_search_options": {}},
    "a search tool": {"tools": [{"type": "web_search"}]},
    "a function with extras": {"tools": [{"type": "function", "function": {"name": "a"}, "x": 1}]},
    "old functions": {"functions": [{"name": "a"}]},
    "an image from the web": {"messages": [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "https://elsewhere.test/a.png"}}]}]},
    "a part with extras": {"messages": [{"role": "user", "content": [
        {"type": "text", "text": "a", "cache_control": {}}]}]},
    "a message with extras": {"messages": [{"role": "user", "content": "a", "audio": {}}]},
    "a message that is no object": {"messages": ["hello"]},
    "an unknown role": {"messages": [{"role": "root", "content": "a"}]},
    "no messages": {"messages": []},
    "messages in words": {"messages": "hello"},
    "sound": {"modalities": ["audio"]},
    "a stored reply": {"store": True},
    "template settings": {"chat_template_kwargs": {}},
    "another model": {"model": "@cf/meta/llama-3.1-8b-instruct"},
    "a dearer model with the same start": {"model": MODEL + "-large"},
    "no model": {"model": None},
    "a list of models": {"model": [MODEL]},
}  # fmt: skip


@pytest.mark.parametrize("name", ATTEMPTS)
def test_nothing_but_plain_chat_with_the_one_model_is_passed_on(name: str) -> None:
    async def talk(w: World) -> None:
        body = {k: v for k, v in ask(**ATTEMPTS[name]).items() if v is not None}
        status, _ = split(await w.send(post(body)))
        if name in ("no counts wanted", "output without end"):
            assert status == 200, "allowed, on the relay's terms"
            assert w.bodies[0]["stream_options"] == {"include_usage": True}
            assert w.bodies[0]["max_tokens"] == 8192
        else:
            assert status in (400, 403)
            assert w.connects == []
            assert w.relay.meter.input_left == SETTINGS.budget_input
            assert (await w.say())[0] == 200, "and the relay goes on"

    run(talk)


# --- What else an agent might send ---


def nested(levels: int) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for _ in range(levels):
        value = {"a": value}
    return {"tools": [{"type": "function", "function": {"name": "a", "parameters": value}}]}


@pytest.mark.parametrize("levels", [relay.MAX_LEVELS + 1, 500, 900, 2_000])
def test_a_request_too_deep_to_be_written_again_is_refused(levels: int) -> None:
    fits = "".join(['{"a":'] * levels + ["{}"] + ["}"] * levels)
    given = json.dumps(ask(**nested(0))).replace('"parameters": {}', f'"parameters": {fits}')

    async def talk(w: World) -> None:
        assert split(await w.send(post(given.encode())))[0] == 400
        assert w.lines()[0].outcome == "refused"
        assert (await w.say(**nested(8)))[0] == 200, "a usual one goes through"

    run(talk)


@scenario({"text": "Hi.", "pause_s": 0.2}, {"text": "Hi."})
async def test_a_waiting_request_is_not_read_before_its_turn(w: World) -> None:
    """Read, it can take many times the memory of its bytes, and 16 may wait."""
    first = asyncio.create_task(w.say())
    await until(lambda: w.connects)
    await w.send(post(b"[" + b"[]," * 100_000 + b"[]]"))
    await first
    assert [entry.outcome for entry in w.lines()] == ["answered", "refused"]


@scenario({"text": "x" * 400, "pause_s": 0.01}, {"text": "Hi."})
async def test_a_request_is_not_sent_for_an_agent_that_is_gone_by_then(w: World) -> None:
    first = asyncio.create_task(w.say())
    await until(lambda: w.connects)
    _, writer = await asyncio.open_connection("127.0.0.1", w.port)
    writer.write(post(ask()))
    await writer.drain()
    writer.close()
    await first
    await until(lambda: len(w.lines()) == 2)
    assert len(w.connects) == 1
    assert (w.lines()[1].outcome, w.lines()[1].reason) == ("refused", "agent-gone")


HEADERS = (
    "Authorization: Bearer of-the-agent", "X-Auth-Key: of-the-agent", "X-Auth-Email: a@b.test",
    "CF-Access-Client-Id: of-the-agent", "Cookie: of=the-agent", "X-Forwarded-Host: agent.test",
    "User-Agent: of-the-agent", "Accept-Encoding: gzip",
)  # fmt: skip


@scenario()
async def test_no_header_of_the_agent_is_passed_on(w: World) -> None:
    status, _ = split(await w.send(post(ask(), *HEADERS)))
    assert status == 200
    headers = w.model.requests[0]["headers"]
    assert headers == {
        "host": "api.cloudflare.com",
        "authorization": f"Bearer {TOKEN}",
        "content-type": "application/json",
        "accept": "text/event-stream",
        "accept-encoding": "identity",
        "user-agent": "agent-tryout-relay",
        "content-length": headers["content-length"],
        "connection": "close",
    }


@scenario()
async def test_no_header_of_the_provider_is_passed_on(w: World) -> None:
    head = (await w.send(post(ask()))).partition(b"\r\n\r\n")[0].decode().split("\r\n")
    names = [line.partition(":")[0].lower() for line in head[1:]]
    assert sorted(names) == ["cache-control", "connection", "content-type", "transfer-encoding"]


BODY = json.dumps(ask()).encode()
MOST = 1 << 20
SECOND = post(ask(model="another"))
WRONG: dict[str, tuple[bytes, str]] = {
    "another path": (post(ask(), line="POST /v1/models HTTP/1.1"), "path"),
    "a path that goes up": (post(ask(), line="POST /v1/../v1/chat/completions HTTP/1.1"), "path"),
    "a question after the path": (post(ask(), line="POST /v1/chat/completions?a=1 HTTP/1.1"),
                                  "path"),
    "another host": (post(ask(), line="POST http://elsewhere.test/v1/chat/completions HTTP/1.1"),
                     "path"),
    "a tunnel": (b"CONNECT api.cloudflare.com:443 HTTP/1.1\r\n\r\n", "path"),
    "another method": (post(ask(), line="PUT /v1/chat/completions HTTP/1.1"), "method"),
    "a method in small letters": (post(ask(), line="post /v1/chat/completions HTTP/1.1"),
                                  "method"),
    "an old version": (post(ask(), line="POST /v1/chat/completions HTTP/0.9"), "form"),
    "a line of one word": (b"POST\r\n\r\n", "form"),
    "two spaces": (post(ask(), line="POST  /v1/chat/completions HTTP/1.1"), "form"),
    "no length": (b"POST /v1/chat/completions HTTP/1.1\r\nHost: a\r\n\r\n" + BODY, "form"),
    "two lengths": (post(ask(), "Content-Length: 5"), "form"),
    "a length with a sign": (b"POST /v1/chat/completions HTTP/1.1\r\nContent-Length: +5\r\n\r\n",
                             "form"),
    "a length in other digits": (
        "POST /v1/chat/completions HTTP/1.1\r\nContent-Length: ²\r\n\r\n".encode("latin-1"),
        "form"),
    "pieces instead of a length": (
        b"POST /v1/chat/completions HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n"
        b"%x\r\n%s\r\n0\r\n\r\n" % (len(BODY), BODY), "form"),
    "a length and pieces": (post(ask(), "Transfer-Encoding: chunked"), "form"),
    "a folded header": (post(ask(), "X-A: 1\r\n  Content-Length: 5"), "form"),
    "a header without a name": (post(ask(), ": 1"), "form"),
    "a space before the colon": (post(ask(), "Content-Length : 5"), "form"),
    "a bare line feed": (post(ask(), "X-A: 1\nContent-Length: 5"), "form"),
    "wait for a go": (post(ask(), "Expect: 100-continue"), "form"),
    "a second request in the same bytes": (post(ask()) + SECOND, "two-in-one"),
    "a second request behind a short length": (
        b"POST /v1/chat/completions HTTP/1.1\r\nContent-Length: %d\r\n\r\n" % len(BODY)
        + BODY + SECOND, "two-in-one"),
    "a head without end": (b"POST /v1/chat/completions HTTP/1.1\r\n" + b"X-A: 1\r\n" * 9_999,
                           "size"),
    "too much": (b"POST /v1/chat/completions HTTP/1.1\r\nContent-Length: 999999999\r\n\r\n",
                 "size"),
    "a byte too much": (post(BODY.ljust(MOST + 1)), "size"),
    "not JSON": (post(b"{"), "json"),
    "no object": (post([ask()]), "json"),
    "not a number": (post(BODY[:-1] + b', "temperature": NaN}'), "json"),
    "not UTF-8": (post(BODY.replace(b"hello", b"\xff\xfe")), "json"),
    "very deep": (post(b'{"messages":' + b"[" * 200_000 + b"]" * 200_000 + b"}"), "json"),
    "a number beyond all": (post(BODY[:-1] + b', "tools": [{"type": "function", "function": '
                                 b'{"name": "a", "parameters": {"a": 1e999}}}]}'), "json"),
    "very many messages": (post(ask([{"role": "user"}] * 60_000)), "size"),
    "very many tools": (post(ask(tools=[{"type": "function", "function": {"name": "a"}}] * 999)),
                        "size"),
}  # fmt: skip


@scenario()
async def test_the_longest_body_is_taken(w: World) -> None:
    assert split(await w.send(post(BODY.ljust(MOST))))[0] == 200


@pytest.mark.parametrize("name", WRONG)
def test_a_request_in_another_form_is_refused_unsent(name: str) -> None:
    data, reason = WRONG[name]

    async def talk(w: World) -> None:
        status, _ = split(await w.send(data))
        assert status in (0, 400, 403, 404, 405, 413)
        assert (await w.say())[0] == 200, "and the relay goes on"

    world = run(talk)
    assert len(world.connects) == 1, "only the good request went out"
    first = world.lines()[0]
    assert (first.outcome, first.reason) == ("refused", reason)


@scenario()
async def test_of_two_values_for_one_name_the_one_that_was_checked_is_sent(w: World) -> None:
    twice = BODY[:-1] + b', "model": "another", "model": "%s"}' % MODEL.encode()
    assert split(await w.send(post(twice)))[0] == 200
    assert w.bodies[0]["model"] == MODEL
    last = BODY[:-1] + b', "model": "another"}'
    assert split(await w.send(post(last)))[0] == 403


@pytest.mark.parametrize("sent", [b"", b"POST /v1/chat/comp", post(ask())[:-5]])
def test_a_client_that_stops_sending_is_dropped(sent: bytes) -> None:
    async def talk(w: World) -> None:
        status, _ = split(await w.send(sent))
        assert status in (0, 408)
        assert w.lines()[0].reason == "slow"

    assert run(talk, limits=QUICK).connects == []


@scenario(limits=QUICK)
async def test_a_client_that_sends_one_byte_at_a_time_is_dropped(w: World) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", w.port)
    start = asyncio.get_running_loop().time()
    with pytest.raises(ConnectionError):
        for byte in post(ask()):
            writer.write(bytes([byte]))
            await writer.drain()
            await asyncio.sleep(0.05)
    assert asyncio.get_running_loop().time() - start < 8, "of the 18 s that it would take"
    assert w.connects == []
    del reader


@pytest.mark.parametrize("pause_s", [None, 0.02])
def test_a_client_that_does_not_keep_up_is_dropped_and_still_pays(pause_s: float | None) -> None:
    """With ``pause_s`` it reads each piece in time, but so slowly that the provider would seem to
    take too long. The log says "failed" for troubles of the provider, and an agent must not be
    able to bring that about."""

    async def talk(w: World) -> None:
        # The system would hold a reply of this length for the client, unless it is told not to.
        w._relay.sockets[0].setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        client = socket.socket()
        client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        client.connect(("127.0.0.1", w.port))
        reader, writer = await asyncio.open_connection(sock=client, limit=1024)
        writer.write(post(ask()))
        while not w.lines():
            if pause_s is not None:
                with contextlib.suppress(ConnectionError):
                    await reader.read(10_000)
            await asyncio.sleep(pause_s or 0.01)
        writer.close()

    (entry,) = run(talk, [{"text": "x" * 120_000}], limits=replace(QUICK, total_s=10)).lines()
    assert (entry.outcome, entry.reason) == ("answered", "agent-gone")
    assert entry.counts == "provider"


@pytest.mark.parametrize("sent", [0, 20, -5, None])
def test_a_client_that_drops_its_connection_is_no_failure(sent: int | None) -> None:
    """At any moment, and without the usual end of a connection."""

    async def talk(w: World) -> None:
        with socket.create_connection(("127.0.0.1", w.port)) as client:
            client.sendall(post(ask())[:sent])
            at_once = struct.pack("ii", 1, 0)
            client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, at_once)
        await until(w.lines)
        assert (await w.say())[0] == 200

    first, second = run(talk).lines()
    assert (first.outcome, first.reason, first.tries) == ("refused", "agent-gone", 0)
    assert second.outcome == "answered"


@pytest.mark.parametrize("step", [
    {"text": "x" * 100, "pause_s": 5},
    {"text": "x" * 24 * 900, "pause_s": 0.01},
])  # fmt: skip
def test_a_reply_that_stalls_or_never_ends_is_given_up(step: Step) -> None:
    async def talk(w: World) -> None:
        await w.say()

    (entry,) = run(talk, [step], limits=QUICK).lines()
    assert (entry.outcome, entry.reason, entry.counts) == ("failed", "too-slow", "estimate")


def test_a_reply_longer_than_any_real_one_is_cut_off() -> None:
    async def talk(w: World) -> None:
        await w.say()

    few = replace(USUAL, reply_bytes=20_000)
    (entry,) = run(talk, [{"text": "x" * 24 * 900}], limits=few).lines()
    assert (entry.outcome, entry.reason, entry.counts) == ("failed", "too-big", "estimate")


def test_many_connections_at_once_do_not_get_in_the_way() -> None:
    async def talk(w: World) -> None:
        idle = [await asyncio.open_connection("127.0.0.1", w.port) for _ in range(40)]
        refused = 0
        for reader, _ in idle:
            answer = await asyncio.wait_for(reader.read(), 5)
            refused += b" 503 " in answer
        assert refused >= 40 - QUICK.connections
        assert (await w.say())[0] == 200
        for _, writer in idle:
            writer.close()

    run(talk, limits=QUICK)


@scenario(*[{"text": "ok", "pause_s": 0.05}] * 3)
async def test_requests_are_passed_on_one_at_a_time(w: World) -> None:
    before: list[int] = []
    real = w.relay.connector

    async def connect(host: str, port: int) -> relay.StreamPair:
        before.append(len(w.lines()))
        return await real(host, port)

    w.relay.connector = connect
    answers = await asyncio.gather(*(w.say() for _ in range(3)))
    assert [status for status, _ in answers] == [200] * 3
    assert before == [0, 1, 2], "each one waits until the one before is counted"


def test_a_flood_of_refused_requests_cannot_push_the_rest_out_of_the_log() -> None:
    async def talk(w: World) -> None:
        for _ in range(relay.MAX_REFUSALS_LOGGED + 25):
            await w.send(b"GET / HTTP/1.1\r\n\r\n")
        assert (await w.say())[0] == 200

    world = run(talk)
    log = read_relay_log(world.log.getvalue())
    assert log.whole and log.unlogged == 25
    assert log.entries[-1].outcome == "answered"
    assert len(log.entries) == relay.MAX_REFUSALS_LOGGED + 1


@scenario()
async def test_a_mistake_in_the_relay_does_not_end_it_and_is_not_an_answer(w: World) -> None:
    async def broken(host: str, port: int) -> relay.StreamPair:
        raise RuntimeError(f"{ACCOUNT} {TOKEN}")

    real, w.relay.connector = w.relay.connector, broken
    answer = await w.send(post(ask()))
    assert split(answer)[0] == 502
    holds_nothing(answer)
    w.relay.connector = real
    assert (await w.say())[0] == 200
    first = w.lines()[0]
    assert (first.outcome, first.reason) == ("failed", "internal-error")
    holds_nothing(w.log.getvalue())


def test_it_can_be_reached_on_one_address_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """The one on the run's own network, which is the only one it has when it starts."""
    monkeypatch.setattr("socket.gethostname", lambda: "relay-container")
    monkeypatch.setattr("socket.gethostbyname", {"relay-container": "172.30.0.3"}.__getitem__)
    assert relay.own_address() == "172.30.0.3"


def test_the_settings_never_print_the_key_or_the_account() -> None:
    holds_nothing(f"{SETTINGS} {SETTINGS!r}")


def test_the_settings_come_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    given = {
        "ACCOUNT_ID": ACCOUNT,
        "API_TOKEN": TOKEN,
        "MODEL": MODEL,
        "LIMITS": "100000,20000,8192",
    }
    for name, value in given.items():
        monkeypatch.setenv(f"TRYOUT_RELAY_{name}", value)
    assert relay.settings_from_environment() == SETTINGS
    for name in given:
        with monkeypatch.context() as without:
            without.delenv(f"TRYOUT_RELAY_{name}")
            with pytest.raises(SystemExit) as caught:
                relay.settings_from_environment()
            holds_nothing(str(caught.value))


def test_the_connection_to_the_provider_checks_its_certificate() -> None:
    context = relay.tls()
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    assert context.minimum_version == ssl.TLSVersion.TLSv1_3


def test_asyncio_does_not_log_a_connection_that_broke(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)

    async def talk(w: World) -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", w.port)
        writer.write(post(ask()))
        await reader.readuntil(b"HTTP/1.1 200")
        writer.transport.abort()
        await asyncio.sleep(0.3)

    run(talk, [{"text": "x" * 200, "pause_s": 0.01}])
    holds_nothing(caplog.text)
    assert "exception was never retrieved" not in caplog.text


# --- What one client can cost the others ---


def test_a_header_of_spaces_costs_hardly_any_time() -> None:
    """Sixteen such lines at once once kept the relay from everything else for many seconds."""
    line = b"X:" + b" " * 40_000 + b"\0"
    began = time.process_time()
    assert relay._HEADER.fullmatch(line) is None
    assert time.process_time() - began < 0.5


@pytest.mark.parametrize(("size", "status"), [(8 * 1024, 200), (8 * 1024 + 1, 413)])
def test_one_line_of_a_header_has_a_length(size: int, status: int) -> None:
    async def talk(w: World) -> None:
        answer = await w.send(post(ask(), "X: " + "a" * (size - 3)))
        assert split(answer)[0] == status

    (entry,) = run(talk).lines()
    assert (entry.outcome, entry.reason) == (("answered", "") if status == 200 else
                                             ("refused", "size"))  # fmt: skip


def test_eight_connections_at_once_and_the_ninth_is_told_so() -> None:
    async def talk(w: World) -> None:
        idle = [await asyncio.open_connection("127.0.0.1", w.port) for _ in range(8)]
        await until(lambda: len(w.relay._open) == 8)
        status, body = split(await w.send(b""))
        assert status == 503 and b"Too many connections" in body
        for _, writer in idle:
            writer.close()

    run(talk)


# --- What the model's template can make of a request ---


def templated_calls(arguments: str) -> str:
    """The arguments of a call as the model's template writes them."""
    return "".join(
        f"<arg_key>{key}</arg_key><arg_value>"
        f"{value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)}</arg_value>"
        for key, value in json.loads(arguments).items()
    )


def calling(arguments: str) -> dict[str, Any]:
    call = {"id": "1", "type": "function", "function": {"name": "f", "arguments": arguments}}
    return {"role": "assistant", "content": "", "tool_calls": [call]}


LIST_TOOL = {"type": "function", "function": {"name": "f", "parameters": {"enum": [1] * 5_000}}}
MANY_KEYS = json.dumps({f"k{n}": [1, 1, 1] for n in range(500)}, separators=(",", ":"))
SHORT_PARTS = [{"type": "text", "text": ""}] * 1_000
TEMPLATED = {
    "tools": (ask(tools=[LIST_TOOL]), json.dumps(LIST_TOOL, ensure_ascii=False)),
    "arguments": (ask([*HELLO, calling(MANY_KEYS)]), templated_calls(MANY_KEYS)),
    "a result in parts": (
        ask([*HELLO, {"role": "tool", "content": SHORT_PARTS}]),
        "".join(f"<tool_response>{part}</tool_response>" for part in SHORT_PARTS),
    ),
}


@pytest.mark.parametrize("name", TEMPLATED)
def test_the_estimate_is_never_below_what_the_template_writes(name: str) -> None:
    request, written = TEMPLATED[name]
    assert relay.Meter(SETTINGS).most_input(request) >= len(written.encode())


THOUGHT = "hm " * 9_000


@pytest.mark.parametrize(
    "old",
    [
        {"role": "assistant", "content": THOUGHT + "</think>fine"},
        {"role": "assistant", "content": [{"type": "text", "text": THOUGHT + "</thi"},
                                          {"type": "text", "text": "nk>fine"}]},
    ],
    ids=["in the content", "across two parts"],
)  # fmt: skip
def test_text_that_the_template_may_leave_out_is_not_taken_for_counted(
    old: dict[str, Any],
) -> None:
    """The model's template drops what stands before "</think>" in an old reply, so what was
    counted for an earlier request need not hold it."""
    meter = relay.Meter(SETTINGS)
    meter.charge(ask([HELLO[0], old, *HELLO]), 1_000, 10, counted=True)
    assert meter.most_input(ask([old, HELLO[0]])) >= len(THOUGHT) + 1_000


def test_content_beside_thoughts_of_its_own_is_kept_by_the_template() -> None:
    meter = relay.Meter(SETTINGS)
    old = {"role": "assistant", "content": THOUGHT + "</think>fine", "reasoning_content": "hm"}
    meter.charge(ask([HELLO[0], old, *HELLO]), 1_000, 10, counted=True)
    assert meter.most_input(ask([old, HELLO[0]])) < len(THOUGHT)


# --- What the model's tokenizer and template fail on ---

LONE = "half a pair: \ud83d"
SCHEMA = {"type": "object", "properties": {LONE: {"type": "string"}}}
UNWRITABLE = {
    "content": ask([{"role": "user", "content": LONE}]),
    "a part": ask([{"role": "user", "content": [{"type": "text", "text": "\udc00"}]}]),
    "thoughts": ask([*HELLO, {"role": "assistant", "content": "", "reasoning_content": LONE}]),
    "a name in a tool": ask(tools=[{"type": "function",
                                    "function": {"name": "f", "parameters": SCHEMA}}]),
}  # fmt: skip


@pytest.mark.parametrize("name", UNWRITABLE)
def test_half_of_a_surrogate_pair_is_refused_unsent(name: str) -> None:
    async def talk(w: World) -> None:
        assert split(await w.send(post(UNWRITABLE[name])))[0] == 400

    world = run(talk)
    (entry,) = world.lines()
    assert (entry.outcome, entry.reason) == ("refused", "json")
    assert world.connects == []


def test_a_whole_surrogate_pair_is_a_character_like_any_other() -> None:
    async def talk(w: World) -> None:
        assert (await w.say([{"role": "user", "content": "\U0001f600"}]))[0] == 200

    run(talk)


@pytest.mark.parametrize(
    "arguments",
    ["", "{", "[1]", '"text"', "5", "null", "true", '{"a": NaN}', '{"a": 1e999}',
     '{"a":' * 100_000 + "1" + "}" * 100_000],
    ids=["nothing", "broken", "a list", "a string", "a number", "null", "true", "nan", "infinity",
         "too deep"],
)  # fmt: skip
def test_the_arguments_of_a_call_must_be_an_object(arguments: str) -> None:
    async def talk(w: World) -> None:
        status, _ = await w.say([*HELLO, calling(arguments)])
        assert status == 400

    world = run(talk)
    (entry,) = world.lines()
    assert (entry.outcome, entry.reason) == ("refused", "field")
    assert world.connects == []


def test_half_a_pair_that_a_model_wrote_into_its_arguments_is_sent_as_another_character() -> None:
    """OpenCode sends back what the model wrote there, and repairs it nowhere."""

    async def talk(w: World) -> None:
        assert (await w.say([*HELLO, calling('{"a": "\\ud83d", "\\ud83d": 1}')]))[0] == 200
        sent = w.bodies[0]["messages"][1]["tool_calls"][0]["function"]["arguments"]
        assert sent == '{"a": "\\ufffd", "\\ufffd": 1}'

    run(talk)


@pytest.mark.parametrize(
    ("written", "sent"),
    [
        (r"\ud800", r"\ufffd"),
        (r"\uDFFF", r"\ufffd"),
        (r"\ud83d\ud83d\ude00", r"\ufffd\ud83d\ude00"),
        (r"\ude00\ud83d", r"\ufffd\ufffd"),
        (r"\\\ud800", r"\\\ufffd"),
        (r"\ud83d\ude00", r"\ud83d\ude00"),
        (r"\\ud800", r"\\ud800"),
        (r"\u005cud800", r"\u005cud800"),
        (r"\n\u00e9 é \"", r"\n\u00e9 é \""),
    ],
)
def test_only_half_a_pair_is_changed_in_the_arguments_of_a_call(written: str, sent: str) -> None:
    arguments = f'{{"a":  "{written}", "n": 1.50}}'
    body = json.dumps(ask([*HELLO, calling(arguments)])).encode()
    call = relay.read_request(body, MODEL)["messages"][1]["tool_calls"][0]
    assert call["function"]["arguments"] == f'{{"a":  "{sent}", "n": 1.50}}'
    assert len(call["function"]["arguments"]) == len(arguments)


@pytest.mark.parametrize("content", [{}, {"content": None}], ids=["left out", "null"])
def test_a_result_of_a_tool_without_content_is_refused(content: dict[str, Any]) -> None:
    """The model's template fails on it."""
    result = {"role": "tool", "tool_call_id": "1", **content}

    async def talk(w: World) -> None:
        assert (await w.say([*HELLO, calling("{}"), result]))[0] == 400

    world = run(talk)
    (entry,) = world.lines()
    assert (entry.outcome, entry.reason) == ("refused", "field")
    assert world.connects == []


# --- A token can be long ---


def in_pieces(pieces: list[str], tokens: int) -> Step:
    """A reply with one piece in each line, that the provider counts as ``tokens``."""
    chunks: list[dict[str, Any]] = [
        {"choices": [{"index": 0, "delta": {"content": piece}}]} for piece in pieces
    ]
    chunks.append({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
    chunks.append({"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": tokens}})
    lines = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
    return {"raw": lines + "data: [DONE]\n\n"}


RULE = "#" * 80 + "\n"  # one token of this model


@pytest.mark.parametrize(("lines", "outcome"), [(200, "answered"), (201, "failed")])
def test_a_reply_is_too_long_only_with_more_pieces_than_tokens_asked_for(
    lines: int, outcome: str
) -> None:
    """Each piece holds a token or more, and a token can hold hundreds of bytes."""

    async def talk(w: World) -> None:
        await w.say(max_tokens=200)

    empty = [""] * 500  # these hold no token
    (entry,) = run(talk, [in_pieces([*empty, *[RULE] * lines], 200)]).lines()
    assert entry.outcome == outcome
    if outcome == "answered":
        assert (entry.output_tokens, entry.counts) == (200, "provider")
    else:
        assert entry.reason == "too-long"


def test_a_server_with_a_certificate_of_its_own_gets_no_connection(tmp_path: Path) -> None:
    key, certificate = tmp_path / "key.pem", tmp_path / "certificate.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-nodes", "-days", "2", "-newkey", "rsa:2048",
         "-subj", "/CN=localhost", "-keyout", str(key), "-out", str(certificate)],
        check=True, capture_output=True,
    )  # fmt: skip
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, key)

    async def main() -> None:
        async def serve(_: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            writer.close()

        server = await asyncio.start_server(serve, "127.0.0.1", 0, ssl=context)
        async with server:
            with pytest.raises(ssl.SSLCertVerificationError):
                await relay._open("127.0.0.1", server.sockets[0].getsockname()[1])

    asyncio.run(main())


# --- Who ended it ---


def test_the_last_line_says_when_the_relay_ended_by_itself() -> None:
    assert read_relay_log(serve_until_its_end(0.5)).by_itself
    assert not read_relay_log('{"event": "end", "logged": 0, "unlogged": 0}').by_itself


def test_a_relay_that_is_told_to_stop_did_not_end_by_itself() -> None:
    log = io.StringIO()
    port = free_port()

    async def main() -> None:
        running = asyncio.create_task(relay.serve(SETTINGS, "127.0.0.1", port, log, 3_600))
        for _ in range(200):
            with contextlib.suppress(OSError):
                _, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.close()
                break
            await asyncio.sleep(0.01)
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(running, 5)

    asyncio.run(main())
    read = read_relay_log(log.getvalue())
    assert read.whole and not read.by_itself


# --- How long a reply may be ---


@scenario({"text": "ok"}, settings=replace(SETTINGS, output=700))
async def test_the_length_of_a_reply_is_asked_for_under_both_names(w: World) -> None:
    """The service's page names max_completion_tokens, and calls max_tokens deprecated."""
    assert (await w.say())[0] == 200
    assert (w.bodies[0]["max_tokens"], w.bodies[0]["max_completion_tokens"]) == (700, 700)


FAR = "word " * 20_000  # 100,000 bytes, for a limit of 100 tokens
TOO_LONG = {
    "text": {"text": FAR},
    "thoughts": {"reasoning": FAR},
    "arguments of a call": {"tools": [{"name": "write", "arguments": {"content": FAR}}]},
}


@pytest.mark.parametrize("name", TOO_LONG)
def test_a_reply_clearly_longer_than_asked_is_broken_off_and_paid_for(name: str) -> None:
    told: list[tuple[int, bytes]] = []

    async def talk(w: World) -> None:
        told.append(await w.say(max_tokens=100))

    world = run(talk, [TOO_LONG[name]])
    (entry,) = world.lines()
    assert (entry.outcome, entry.reason, entry.counts) == ("failed", "too-long", "estimate")
    body = told[0][1]
    got = sum(relay._text_bytes(c["delta"]) for o in objects(body) for c in o["choices"])
    assert b"[DONE]" not in body and got <= 16 * 100 + 4096, "no more than that is passed on"
    # What had come by then was more than asked for, so it is charged as that.
    assert entry.output_tokens > 16 * 100 + 4096, "a token for each byte that came"
    assert world.relay.meter.output_left == SETTINGS.budget_output - entry.output_tokens


@pytest.mark.parametrize(("limit", "size"), [(1, 4_000), (500, 12_000), (8192, 100_000)])
def test_a_reply_that_may_be_as_long_as_asked_is_passed_on(limit: int, size: int) -> None:
    """A token is often several letters, and now and then a long run of them."""

    async def talk(w: World) -> None:
        status, body = await w.say(max_tokens=limit)
        assert status == 200 and len(text_of(body)) == size

    (entry,) = run(talk, [{"text": "x" * size}]).lines()
    assert (entry.outcome, entry.counts) == ("answered", "provider")


# --- Its own end ---


def free_port() -> int:
    with socket.socket() as found:
        found.bind(("127.0.0.1", 0))
        return int(found.getsockname()[1])


def serve_until_its_end(lasts_s: float, *, sleeps: Callable[[], None] | None = None) -> str:
    """The log of a relay that nobody stops, with one request still coming in at its end.
    ``sleeps`` is called once the request is open."""
    log = io.StringIO()
    port = free_port()

    async def main() -> None:
        running = asyncio.create_task(relay.serve(SETTINGS, "127.0.0.1", port, log, lasts_s))
        for _ in range(200):
            with contextlib.suppress(OSError):
                _, writer = await asyncio.open_connection("127.0.0.1", port)
                break
            await asyncio.sleep(0.01)
        writer.write(b"POST /v1/chat/completions HTTP/1.1\r\n")
        await asyncio.sleep(0.1)
        assert not running.done(), "not before its time"
        if sleeps:
            sleeps()
        await asyncio.wait_for(running, 5)
        with pytest.raises(OSError):
            await asyncio.open_connection("127.0.0.1", port)
        writer.close()

    asyncio.run(main())
    return log.getvalue()


def test_the_relay_ends_by_itself_and_its_log_is_whole() -> None:
    log = read_relay_log(serve_until_its_end(0.5))
    assert log.whole and [entry.outcome for entry in log.entries] == ["stopped"]


def test_it_ends_by_the_clock_on_the_wall(monkeypatch: pytest.MonkeyPatch) -> None:
    """A computer that slept for an hour has not run for an hour, but the hour is over."""
    later: list[float] = []
    real = time.time
    monkeypatch.setattr(relay.time, "time", lambda: real() + sum(later))
    log = serve_until_its_end(3_600, sleeps=lambda: later.append(3_601.0))
    assert read_relay_log(log).whole


def test_how_long_it_lasts_comes_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRYOUT_RELAY_LASTS_S", "2100")
    assert relay.lasts_from_environment() == 2100
    for wrong in ("", "soon"):
        monkeypatch.setenv("TRYOUT_RELAY_LASTS_S", wrong)
        with pytest.raises(SystemExit):
            relay.lasts_from_environment()
    monkeypatch.delenv("TRYOUT_RELAY_LASTS_S")
    with pytest.raises(SystemExit):
        relay.lasts_from_environment()


# --- Rules that no other test holds ---


def stopped_by_the_relay(line: str) -> None:
    """A reply of one line that is stopped, and of which the agent sees nothing."""
    answers: list[bytes] = []

    async def talk(w: World) -> None:
        answers.append(await w.send(post(ask())))

    world = run(talk, [{"raw": f'data: {{"choices": []}}\n\n{line}\n\ndata: [DONE]\n\n'}])
    assert world.lines()[0].outcome == "withheld", line
    holds_nothing(answers[0])
    assert line.encode() not in answers[0]


@pytest.mark.parametrize(
    "line", [": {}", "data: not JSON {}", "event: {}", 'data: {{"cut": "{}'],
    ids=["a comment", "text", "another field", "broken JSON"],
)  # fmt: skip
@pytest.mark.parametrize("secret", [TOKEN, ACCOUNT], ids=["key", "account"])
def test_the_key_is_looked_for_in_lines_that_are_not_json(line: str, secret: str) -> None:
    stopped_by_the_relay(line.format(secret))


@pytest.mark.parametrize("encode", [base64.b64encode, base64.urlsafe_b64encode])
@pytest.mark.parametrize("before", [0, 1, 2])
@pytest.mark.parametrize("secret", [TOKEN, ACCOUNT], ids=["key", "account"])
def test_the_key_is_found_in_base64_wherever_it_begins(
    secret: str, before: int, encode: Callable[[bytes], bytes]
) -> None:
    text = encode(b"." * before + secret.encode() + b" and more").decode()
    chunk = {"choices": [{"index": 0, "delta": {"content": text}}]}
    stopped_by_the_relay(f"data: {json.dumps(chunk)}")


READ = {"name": "read", "description": "Reads."}
CALL = {"id": "1", "type": "function", "function": {"name": "read", "arguments": "{}"}}
ONE_MORE = {"url": "http://elsewhere.test/a.png"}


def said(call: dict[str, Any]) -> dict[str, Any]:
    return ask([*HELLO, {"role": "assistant", "content": "", "tool_calls": [call]}])


EXTRA = {
    "in a tool": ask(tools=[{"type": "function", "function": READ, **ONE_MORE}]),
    "in a tool's function": ask(tools=[{"type": "function", "function": {**READ, **ONE_MORE}}]),
    "in a call": said({**CALL, **ONE_MORE}),
    "in a call's function": said({**CALL, "function": {**CALL["function"], **ONE_MORE}}),
}


@pytest.mark.parametrize("name", EXTRA)
def test_a_field_that_is_not_listed_is_not_passed_on_from_inside(name: str) -> None:
    async def talk(w: World) -> None:
        assert split(await w.send(post(EXTRA[name])))[0] == 400

    world = run(talk)
    (entry,) = world.lines()
    assert (entry.outcome, entry.reason) == ("refused", "field")
    assert world.connects == []


def test_every_wait_and_size_of_the_relay_has_a_limit() -> None:
    given = relay.Relay(SETTINGS, io.StringIO()).limits
    most = {
        "head_s": 10, "body_s": 30, "connect_s": 15, "first_s": 180, "idle_s": 120, "write_s": 30,
        "total_s": 900, "pause_s": 2, "hold_s": 300, "requests": 1000, "body_bytes": 1 << 20,
        "reply_bytes": 16 << 20, "connections": 8,
    }  # fmt: skip
    got = asdict(given)
    assert got.pop("gap_s") == 1.0, "the provider allows 300 a minute"
    assert got.keys() == most.keys()
    for name, value in got.items():
        assert 0 < value <= most[name], name
