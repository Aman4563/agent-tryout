"""The way to one hosted model, without the key: chat requests in, streamed replies out.

This file is copied alone into the relay image, so module-level imports are standard library
only. Run it as ``python relay.py``; it reads ``TRYOUT_RELAY_ACCOUNT_ID``, ``.._API_TOKEN``,
``.._MODEL`` and ``.._LIMITS`` (tokens for the run's input, for its output and for one reply,
with commas) and ``.._LASTS_S``, listens on port 8080 and writes one JSON line per request to
stdout, and a last one when it ends, which says whether it ended by itself.

The agent is not trusted, and neither is the code of its task, which shares its network:

- Only ``POST /v1/chat/completions`` for the one model is taken. The body is read strictly and
  written anew from the fields listed here, so what is sent is what was checked. Fields that
  could make the provider fetch something from the web are not on the list.
- No header of the agent goes out and none of the provider comes back. The key and the account
  are added here, for one fixed address, with normal certificate checks. No redirect is
  followed. A reply that holds one of the two is stopped, and so is one that runs on far past
  its limit: in bytes, and in more pieces than the tokens it may have.
- A request is sent only if the most it can use still fits the run's budget. What it did use is
  what the provider counted; without those counts it is the most it could have used, and the
  line says "estimate". Requests go out one at a time, so nothing is reserved twice.
- When the provider has no room for a request, the relay waits and sends it again, so the agent
  only sees a slow answer. How long it waited is in the log: the agent could only claim it.
- Four things end a run for good, and nothing more is sent: the budget is used up (a request did
  not fit, a reply was cut to fit, or there were too many requests), the provider's free
  allowance is, the provider refuses the key, or it had no room for too long.
- The relay has an end of its own, by the clock on the wall: if nobody stops it, because the
  program that started it is gone, it stops by itself then, and its process no longer holds the
  key. (The container's settings hold it until the container is removed.)
- Every read, write and wait has an end, and so has the memory a request can take. A client
  that hangs up, or reads too slowly, has its reply read to the end, for the counts.
- A line in the log holds numbers and fixed words, never anything the agent or the provider
  wrote, and no flood of requests can hide the line that ended the run. So the end of a run can
  be judged from it. "failed" is never the doing of a client that is slow or goes away.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import math
import os
import re
import signal
import socket
import ssl
import sys
import time
from collections import Counter, deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Literal, TextIO, cast, get_args

HOST, PORT = "api.cloudflare.com", 443
PATH = "/v1/chat/completions"
LISTEN_PORT = 8080
# Added to every estimate, for what the provider's chat template puts around the messages.
TEMPLATE_TOKENS = 1024
MAX_REFUSALS_LOGGED = 1000  # further ones are counted: a flood must not hide the other lines
MAX_MESSAGES, MAX_TOOLS, MAX_LEVELS = 2000, 200, 32  # in one request
MAX_HEADER_LINE = 8 * 1024
# A reply is broken off once it holds more text than this for each token it may have, and a
# spare for a short limit. A token is about four bytes, so only a reply that the service does
# not end at the limit gets there.
MOST_BYTES_A_TOKEN, SPARE_REPLY_BYTES = 16, 4096
_LINE = 1 << 20

StreamPair = tuple[asyncio.StreamReader, asyncio.StreamWriter]
Connector = Callable[[str, int], Awaitable[StreamPair]]
Outcome = Literal[
    "answered",  # the reply was passed on
    "cut",  # it was, and it ends where the budget does
    "budget",  # not sent: it could have passed the run's budget, or that is used up
    "refused",  # not sent: not a request the relay takes; the reason says why
    "allowance",  # the provider's free allowance for the day is used up
    "rate",  # the provider had no room, or wanted fewer requests, for too long
    "key",  # the provider refuses the key, the account or the use of the model
    "rejected",  # the provider takes the request for a wrong one
    "failed",  # no connection, an error of the provider, or a reply that broke off
    "withheld",  # the reply held the key or the account ID
    "stopped",  # the relay was stopped before the end
]

Ending = Literal["budget", "allowance", "key", "rate"]


@dataclass(frozen=True)
class Settings:
    account_id: str = field(repr=False)
    api_token: str = field(repr=False)
    model: str
    budget_input: int  # tokens for the whole run
    budget_output: int
    output: int  # tokens in one reply


@dataclass(frozen=True)
class Limits:
    head_s: float = 10.0  # until a request's head is there, however slowly it comes
    body_s: float = 30.0
    connect_s: float = 15.0
    first_s: float = 180.0  # until the provider begins to answer
    idle_s: float = 120.0  # between two pieces of a reply
    write_s: float = 30.0  # the most a reply waits for the agent to read, all pieces together
    total_s: float = 900.0
    gap_s: float = 1.0  # from one request to the next: the provider allows 300 a minute
    pause_s: float = 2.0  # before a refused request is sent again; then twice as long each time
    hold_s: float = 300.0  # the most a request waits for the provider to have room
    requests: int = 1000  # in one run; a real one has about a hundred
    body_bytes: int = 1 << 20
    reply_bytes: int = 16 << 20
    connections: int = 8


@dataclass
class RelayEntry:
    """One request, as logged when it is over."""

    ts: str
    outcome: Outcome = "refused"
    reason: str = ""
    status: int = 0  # what the agent was told; 0: nothing
    upstream_status: int = 0  # what the provider said; 0: it was not asked, or said nothing
    upstream_code: int = 0
    request_bytes: int = 0
    reply_bytes: int = 0
    first_ms: int | None = None  # until the first piece of the reply was passed on
    ms: int = 0
    held_ms: int = 0  # of these: waited because the provider had no room
    retry_after_s: int | None = None  # when it last said to come back, if it named a time
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int | None = None  # None: the provider says nothing about them
    counts: Literal["none", "provider", "estimate"] = "none"
    model: Literal["", "as-asked", "other", "untold"] = ""
    tries: int = 0  # how often it was sent to the provider, or would have been but for the net


@dataclass(frozen=True)
class RelayLog:
    """The lines of one relay. Not ``whole``: the relay did not get to its last line, or a line
    is damaged, so nothing can be said about what is missing."""

    entries: list[RelayEntry]
    whole: bool
    unlogged: int  # requests that were not sent, and only counted
    by_itself: bool = False  # nobody stopped the relay: it reached the end of its time

    @property
    def used(self) -> tuple[int, int]:
        """The run's input and output tokens."""
        return (
            sum(entry.input_tokens for entry in self.entries),
            sum(entry.output_tokens for entry in self.entries),
        )

    @property
    def estimated(self) -> int:
        """How many of the requests the provider did not count."""
        return sum(entry.counts == "estimate" for entry in self.entries)

    @property
    def held_ms(self) -> int:
        """How much of the run's time went by because the provider had no room."""
        return sum(entry.held_ms for entry in self.entries)

    @property
    def ended(self) -> RelayEntry | None:
        """The request that ended the run, if one did: after it nothing more was sent."""
        ends = ("cut", *get_args(Ending))
        return next((entry for entry in self.entries if entry.outcome in ends), None)

    @property
    def ended_by(self) -> Ending | None:
        if self.ended is None:
            return None
        return "budget" if self.ended.outcome == "cut" else cast(Ending, self.ended.outcome)


def read_relay_log(text: str) -> RelayLog:
    entries: list[RelayEntry] = []
    end: dict[str, Any] | None = None
    damaged = False
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
            if raw.get("event") == "end":
                damaged = damaged or end is not None
                end = raw
                continue
            entry = RelayEntry(**raw)
            damaged = damaged or end is not None or entry.outcome not in get_args(Outcome)
            entries.append(entry)
        except (ValueError, TypeError, AttributeError):
            damaged = True
    whole = end is not None and not damaged and end.get("logged") == len(entries)
    unlogged = int(end["unlogged"]) if whole and end else 0
    return RelayLog(entries, whole, unlogged, bool(end and end.get("by_itself")))


class Refusal(Exception):
    """A request that is not sent, or a reply that does not come: what the agent is told, and a
    fixed word for the log."""

    def __init__(self, outcome: Outcome, reason: str, status: int, text: str) -> None:
        super().__init__(reason)
        self.outcome, self.reason, self.status, self.text = outcome, reason, status, text


def _refuse(reason: str, status: int, text: str) -> Refusal:
    return Refusal("refused", reason, status, text)


def _used_up(reason: str = "") -> Refusal:
    return Refusal("budget", reason, 402, "The budget of this run is used up. It ends here.")


def _broken() -> Refusal:
    return Refusal("failed", "broken-reply", 502, "The provider had an error.")


# --- What the agent sends ---

# The value is taken with the blanks around it, and stripped afterwards: a pattern that skips them
# first tries every place to split a long run of blanks, at a cost that grows with its square.
_HEADER = re.compile(rb"([!#$%&'*+.^_`|~0-9A-Za-z-]+):([^\r\n\0]*)")
_LENGTH = re.compile(rb"[0-9]{1,9}")
_ROLES = ("system", "user", "assistant", "tool")


async def _receive(reader: asyncio.StreamReader, limits: Limits) -> bytes:
    """The body of the one request on a connection."""
    try:
        async with asyncio.timeout(limits.head_s):
            head = await reader.readuntil(b"\r\n\r\n")
    except asyncio.LimitOverrunError:
        raise _refuse("size", 413, "The head of the request is too long.") from None
    except asyncio.IncompleteReadError:
        raise _refuse("form", 400, "The request has no end.") from None
    except TimeoutError:
        raise _refuse("slow", 408, "The request came too slowly.") from None
    first, *lines = head[:-4].split(b"\r\n")
    parts = first.split(b" ")
    if len(parts) != 3 or parts[2] != b"HTTP/1.1":
        raise _refuse("form", 400, "This is not an HTTP/1.1 request.")
    if parts[1] != PATH.encode():
        raise _refuse("path", 404, f"Only {PATH} is here.")
    if parts[0] != b"POST":
        raise _refuse("method", 405, "Only POST is taken.")
    if any(len(line) > MAX_HEADER_LINE for line in lines):
        raise _refuse("size", 413, "A line of the head is too long.")
    headers = [_HEADER.fullmatch(line) for line in lines]
    if not all(headers):
        raise _refuse("form", 400, "A header is not in the right form.")
    named = [(found[1].lower(), found[2].strip()) for found in headers if found]
    lengths = [value for name, value in named if name == b"content-length"]
    unread = {b"transfer-encoding", b"expect", b"content-encoding"}
    if len(lengths) != 1 or not _LENGTH.fullmatch(lengths[0]) or unread & {n for n, _ in named}:
        raise _refuse("form", 400, "The request needs one Content-Length and a plain body.")
    size = int(lengths[0])
    if size > limits.body_bytes:
        raise _refuse("size", 413, "The request is too long.")
    try:
        async with asyncio.timeout(limits.body_s):
            body = await reader.readexactly(size)
    except asyncio.IncompleteReadError:
        raise _refuse("form", 400, "The request is shorter than it says.") from None
    except TimeoutError:
        raise _refuse("slow", 408, "The request came too slowly.") from None
    # Bytes that come later are never read: the connection is closed after the reply.
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(0.01):
            if await reader.read(1):
                raise _refuse("two-in-one", 400, "One request on each connection.")
    return body


def _finite(text: str) -> float:
    value = float(text)
    if value - value != 0:
        raise ValueError("NaN and Infinity are not JSON")
    return value


def _has(value: Any, needed: Mapping[str, type], other: Mapping[str, type] | None = None) -> bool:
    """An object with all ``needed`` fields, perhaps some ``other`` ones, and no more."""
    fields = {**needed, **(other or {})}
    return (
        isinstance(value, dict)
        and needed.keys() <= value.keys() <= fields.keys()
        and all(type(item) is fields[name] for name, item in value.items())
    )


def _content(value: Any) -> bool:
    """Text only: a part of another kind could be an address for the provider to fetch."""
    if value is None or isinstance(value, str):
        return True
    parts: list[Any] = value if isinstance(value, list) else [None]
    return all(_has(part, {"type": str, "text": str}) and part["type"] == "text" for part in parts)


def _object_text(text: str) -> bool:
    """Whether ``text``, the arguments of a call, is a JSON object. The model's template fails on
    anything else, and the failure would look like one of the provider."""
    try:
        value = json.loads(text, parse_constant=_finite, parse_float=_finite)
        json.dumps(value)  # it is written once more, to be counted
    except (ValueError, RecursionError):
        return False
    return isinstance(value, dict)


# An escape in JSON: a whole surrogate pair, half of one, or any other. They are taken from the
# left, so that the "ud800" behind an escaped backslash is no escape.
_ESCAPE = re.compile(
    r"\\(?:u[dD][89abAB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}"
    r"|(u[dD][89a-fA-F][0-9a-fA-F]{2})"
    r"|.)"
)


def _without_halves(arguments: str) -> str:
    """``arguments`` with U+FFFD for each half of a surrogate pair that is written as an escape.
    A model can write one, the agent sends it back as it is, and the tokenizer fails on it."""
    return _ESCAPE.sub(lambda found: "\\ufffd" if found[1] else found[0], arguments)


def _message(value: Any) -> bool:
    if not isinstance(value, dict) or value.get("role") not in _ROLES:
        return False
    if not _content(value.get("content")):
        return False
    if value["role"] == "tool" and value.get("content") is None:  # the template fails on it
        return False
    calls = value.get("tool_calls", [])
    if not isinstance(calls, list) or not all(
        _has(call, {"id": str, "type": str, "function": dict})
        and call["type"] == "function"
        and _has(call["function"], {"name": str, "arguments": str})
        and _object_text(call["function"]["arguments"])
        for call in calls
    ):
        return False
    text = {"role": str, "tool_call_id": str, "reasoning_content": str}
    rest = {k: v for k, v in value.items() if k not in ("content", "tool_calls")}
    return _has(rest, {"role": str}, text)


def _shallow(value: Any, levels: int = MAX_LEVELS) -> bool:
    """Whether ``value`` can be written again without running out of stack."""
    items = value.values() if isinstance(value, dict) else value
    inner = items if isinstance(value, dict | list) else ()
    return levels >= 0 and all(_shallow(item, levels - 1) for item in inner)


def _tool(value: Any) -> bool:
    return (
        _has(value, {"type": str, "function": dict})
        and value["type"] == "function"
        and _has(value["function"], {"name": str}, {"description": str, "parameters": dict})
        and _shallow(value["function"])
    )


def _number(value: Any) -> bool:
    return type(value) in (int, float) and 0 <= value <= 2


def _list_of(check: Callable[[Any], bool]) -> Callable[[Any], bool]:
    return lambda value: isinstance(value, list) and all(check(item) for item in value)


# Every field that is passed on, and what it may hold. All others are refused by name.
_FIELDS: dict[str, Callable[[Any], bool]] = {
    "model": lambda value: isinstance(value, str),
    "messages": lambda value: bool(value) and _list_of(_message)(value),
    "tools": _list_of(_tool),
    "tool_choice": lambda value: value in ("auto", "none", "required"),
    "temperature": _number,
    "top_p": _number,
    "max_tokens": lambda value: type(value) is int and value > 0,
    "stream": lambda value: value is True,
    "stream_options": lambda value: _has(value, {"include_usage": bool}),
}


def read_request(body: bytes, model: str) -> dict[str, Any]:
    """The request in ``body``, or Refusal. Of a name given twice the last value counts, here
    and at the provider, because the body is written anew."""
    try:
        request = json.loads(body.decode("utf-8"), parse_constant=_finite, parse_float=_finite)
    except (ValueError, RecursionError):
        raise _refuse("json", 400, "The body is not JSON.") from None
    if not isinstance(request, dict):
        raise _refuse("json", 400, "The body is not a JSON object.")
    asked = request.get("model")
    if isinstance(asked, str) and asked != model:
        raise _refuse("model", 403, "This model is not available here.")
    for name, most in (("messages", MAX_MESSAGES), ("tools", MAX_TOOLS)):
        if isinstance(request.get(name), list) and len(request[name]) > most:
            raise _refuse("size", 413, "The request has too many parts.")
    for name, value in request.items():
        if name not in _FIELDS or not _FIELDS[name](value):
            raise _refuse("field", 400, "The request has a field that is not passed on.")
    if not {"model", "messages", "stream"} <= request.keys():
        raise _refuse("field", 400, "The request needs a model, messages and stream.")
    for message in request["messages"]:
        for call in message.get("tool_calls", []):
            call["function"]["arguments"] = _without_halves(call["function"]["arguments"])
    try:  # the model's tokenizer fails on half a pair, which JSON can write and UTF-8 cannot
        json.dumps(request, ensure_ascii=False).encode()
    except UnicodeEncodeError:
        raise _refuse("json", 400, "A text holds half of a surrogate pair.") from None
    return request


def _dump(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":")).encode()


# --- The budget ---

# What the model's chat template makes of a request can be longer than the request, and it can
# leave parts of it out. The template that is counted here is the model's public one, read on
# 2026-12-25 at https://huggingface.co/zai-org/GLM-4.7-Flash/blob/main/chat_template.jinja
# Its marks, such as <arg_key>, are one token each, so a token for each byte stays above it.


Part = tuple[bytes, int]  # a hash of the tools or of one message, and its size


def _visible(content: Any) -> str:
    """The text of a message as the template joins it."""
    if isinstance(content, list):
        return "".join(part["text"] for part in content)
    return content or ""


def _written_arguments(arguments: str) -> int:
    """The bytes the template writes for the arguments of a call: each name and value between
    marks, and a value that is not text as JSON with a blank after each comma and colon."""
    size = 0
    for name, value in json.loads(arguments).items():
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        written = f"<arg_key>{name}</arg_key><arg_value>{text}</arg_value>"
        size += len(written.encode("utf-8", "surrogatepass"))
    return size


def _size(message: dict[str, Any]) -> int:
    """The bytes of a message, or what the template writes for it if that is more."""
    size = len(_dump(message))
    for call in message.get("tool_calls", []):
        arguments = call["function"]["arguments"]
        size += max(0, _written_arguments(arguments) - len(_dump(arguments)))
    content = message.get("content")
    if message["role"] == "tool" and isinstance(content, list):
        # The parts of a result are written as they look in the template's own language.
        written = sum(len(f"\n<tool_response>{part}</tool_response>".encode()) for part in content)
        size += max(0, written - len(_dump(content)))
    return size


def _parts(request: dict[str, Any]) -> list[Part]:
    """What the provider counts in a request: the tools, and each message."""
    # The template writes the tools with a blank after each comma and colon, as json.dumps does.
    tools = json.dumps([request.get("tools"), request.get("tool_choice")]).encode()
    parts = [(hashlib.sha256(tools).digest(), len(tools))]
    for message in request["messages"]:
        parts.append((hashlib.sha256(_dump(message)).digest(), _size(message)))
    return parts


def _may_be_left_out(message: dict[str, Any]) -> int:
    """The bytes of a message that the template writes in one conversation and not in another:
    old thoughts, and, in a reply that names none, what stands before "</think>" in its text."""
    thoughts = message.get("reasoning_content")
    size = len(_dump(thoughts)) if thoughts else 0
    content = message.get("content")
    if message["role"] == "assistant" and thoughts is None and "</think>" in _visible(content):
        size += len(_dump(content))
    return size


class Meter:
    """What is left of the run's tokens."""

    def __init__(self, settings: Settings) -> None:
        self.input_left = settings.budget_input
        self.output_left = settings.budget_output
        self._output = settings.output
        self._counted: deque[tuple[list[Part], int]] = deque(maxlen=16)  # with their tokens

    def most_input(self, request: dict[str, Any]) -> int:
        """The most tokens the provider can count for ``request``. If it goes on from an earlier
        one, that is what was counted for the earlier one, and a token for each byte that is
        new. For another conversation, what was in an earlier request can't be more than was
        counted for all of that one. But some text the model's template leaves out of old
        replies, so an earlier count may not hold it. Without any of this, it is a token for
        each byte."""
        parts = _parts(request)
        most = sum(size for _, size in parts)
        left_out = sum(map(_may_be_left_out, request["messages"]))
        for before, tokens in reversed(self._counted):
            new = Counter(parts) - Counter(before)
            rest = sum(size * times for (_, size), times in new.items())
            if parts[: len(before)] == before:
                return tokens + rest + TEMPLATE_TOKENS
            most = min(most, tokens + rest + left_out)
        return most + TEMPLATE_TOKENS

    def allow(self, request: dict[str, Any]) -> tuple[int, int]:
        """The most input and output tokens ``request`` can use, or Refusal if that is more
        than is left."""
        most = self.most_input(request)
        if most > self.input_left or self.output_left < 1:
            raise _used_up()
        return most, min(self.asked_output(request), self.output_left)

    def asked_output(self, request: dict[str, Any]) -> int:
        return min(request.get("max_tokens", self._output), self._output)

    def charge(self, request: dict[str, Any], input_: int, output: int, *, counted: bool) -> None:
        self.input_left -= input_
        self.output_left -= output
        if counted:
            self._counted.append((_parts(request), input_))


# --- What the provider answers ---


def _count(usage: dict[str, Any], name: str) -> int | None:
    value = usage.get(name)
    return value if type(value) is int and 0 <= value < 1 << 40 else None


def _text_bytes(value: Any) -> int:
    """The bytes of what a model wrote in one delta of a reply, under whatever name."""
    size, left = 0, [value]
    while left:
        item = left.pop()
        if isinstance(item, str):
            size += len(item.encode("utf-8", "surrogatepass"))
        elif isinstance(item, list):
            left += item
        elif isinstance(item, dict):  # these three name things and are not the model's text
            left += [v for name, v in item.items() if name not in ("role", "id", "type")]
    return size


class _Reply:
    """What the lines of a streamed reply say about it."""

    def __init__(self, model: str, max_tokens: int) -> None:
        self._model = model
        self._max_tokens = max_tokens
        self._most_bytes = max_tokens * MOST_BYTES_A_TOKEN + SPARE_REPLY_BYTES
        self.written = 0  # bytes of the model's text so far
        self.pieces = 0  # deltas that hold some of it
        self.usage: tuple[int, int, int | None] | None = None
        self.finish: str | None = None
        self.done = False
        self.model: Literal["as-asked", "other", "untold"] = "untold"
        self.error = False

    def read(self, line: bytes) -> Any:
        """Take in one line, and return what it holds as JSON (None for anything else)."""
        data = line.strip().removeprefix(b"data:").strip()
        if data == b"[DONE]":
            self.done = True
        try:
            value = json.loads(data)
        except (ValueError, RecursionError):
            return None
        if not isinstance(value, dict):
            return value
        self.error = bool(value.get("error") or value.get("errors"))
        if isinstance(value.get("model"), str) and self.model != "other":
            self.model = "as-asked" if value["model"] == self._model else "other"
        usage = value.get("usage")
        if isinstance(usage, dict):
            input_, output = _count(usage, "prompt_tokens"), _count(usage, "completion_tokens")
            details = usage.get("prompt_tokens_details")
            cached = _count(details, "cached_tokens") if isinstance(details, dict) else None
            if input_ and output is not None:  # no request has 0 tokens
                self.usage = input_, output, cached
        choices = value.get("choices")
        for choice in choices if isinstance(choices, list) else []:
            if not isinstance(choice, dict):
                continue
            size = _text_bytes(choice.get("delta"))
            self.written += size
            self.pieces += size > 0
            if isinstance(choice.get("finish_reason"), str):
                self.finish = choice["finish_reason"]
        return value

    @property
    def too_long(self) -> bool:
        # A token can hold hundreds of bytes, such as a line of "#". Each piece of a stream that
        # holds text holds a token or more, so only more pieces than tokens say it is too long.
        return self.written > self._most_bytes and self.pieces > self._max_tokens


def _forms(value: str) -> list[bytes]:
    """``value`` as a reply could hold it: in base64, at each of its three alignments, or as it
    is (compared without regard to case)."""
    raw = value.encode()
    forms = {raw.lower(), raw.hex().encode()}
    for encode in (base64.b64encode, base64.urlsafe_b64encode):
        for shift in range(3):
            text = encode(b"\0" * shift + raw)
            forms.add(text[4 if shift else 0 : (shift + len(raw)) // 3 * 4])
    return sorted(forms)


async def _head(reader: asyncio.StreamReader) -> tuple[int, dict[str, str]]:
    status = 100
    while 100 <= status < 200:  # such a one only announces the answer
        head = (await reader.readuntil(b"\r\n\r\n"))[:-4].decode("latin-1")
        first, *lines = head.split("\r\n")
        status = int(first.split(" ")[1])
    pairs = (line.partition(":") for line in lines)
    return status, {name.strip().lower(): value.strip().lower() for name, _, value in pairs}


async def _pieces(
    reader: asyncio.StreamReader, headers: dict[str, str], idle_s: float
) -> AsyncIterator[bytes]:
    """The body of the provider's answer as it comes in. EOFError if it breaks off."""

    async def wait(read: Awaitable[bytes]) -> bytes:
        async with asyncio.timeout(idle_s):
            return await read

    if "chunked" in headers.get("transfer-encoding", ""):
        while size := int((await wait(reader.readline())).split(b";")[0], 16):
            while size > 0:
                piece = await wait(reader.read(min(size, _LINE)))
                if not piece:
                    raise EOFError
                size -= len(piece)
                yield piece
            await wait(reader.readexactly(2))
        return
    left = int(headers["content-length"]) if "content-length" in headers else None
    while left is None or left > 0:
        piece = await wait(reader.read(_LINE if left is None else min(left, _LINE)))
        if not piece:
            if left is None:
                return
            raise EOFError
        left = None if left is None else left - len(piece)
        yield piece


def _code(body: bytes) -> int:
    """The number of the provider's error."""
    try:
        value = json.loads(body)
        errors = value.get("errors") or [value.get("error")]
        code = int(errors[0]["code"])
    except (ValueError, TypeError, LookupError, AttributeError, RecursionError):
        return 0
    return code if 0 <= code < 1_000_000 else 0


def _seconds(said: str) -> int | None:
    """What a Retry-After header says: a number of seconds, or a date."""
    if re.fullmatch(r"[0-9]{1,9}", said):
        return int(said)
    try:
        left = parsedate_to_datetime(said) - datetime.now(UTC)
    except (ValueError, TypeError, OverflowError):
        return None
    return max(0, math.ceil(left.total_seconds()))


def _refused_by_provider(status: int, code: int, body: bytes) -> Refusal:
    """The provider's refusal in the relay's own words. A status and words that OpenCode takes
    for a passing trouble are used only where trying again makes sense."""
    if code == 3036 or (status == 429 and b"daily free allocation" in body.lower()):
        text = "The free allowance of the day is used up. This run ends here."
        return Refusal("allowance", "", 402, text)
    if status == 429 or (code == 3040 and status >= 400):
        text = "The provider had no room for too long. This run ends here."
        return Refusal("rate", "", 403, text)
    if status == 401 or (status == 403 and code):
        return Refusal("key", "", 403, "The provider refuses the key. This run ends here.")
    if status == 413:
        return Refusal("rejected", "", 413, "The request is too long for the model.")
    if status == 408 or not 400 <= status < 500:
        return Refusal("failed", "provider-error", 502, "The provider had an error.")
    # A 403 without a code is not the provider's own: a filter in front of it took offence at
    # the text, which the agent writes. So it says nothing about the key.
    reason = "filter" if status == 403 else ""
    return Refusal("rejected", reason, 400, "The provider does not take this request.")


# --- The relay ---

_PHRASES = {
    400: "Bad Request", 402: "Payment Required", 403: "Forbidden", 404: "Not Found",
    405: "Method Not Allowed", 408: "Request Timeout", 413: "Content Too Large",
    502: "Bad Gateway", 503: "Service Unavailable",
}  # fmt: skip


class _Agent:
    """The agent's end of a connection. Once it is gone, or does not read, nothing more is
    written to it."""

    def __init__(self, writer: asyncio.StreamWriter, wait_s: float) -> None:
        self._writer, self._wait_s = writer, wait_s
        self.gone = False
        self.status = 0

    async def send(self, data: bytes) -> None:
        if self.gone:
            return
        began = time.monotonic()
        try:
            async with asyncio.timeout(self._wait_s):
                self._writer.write(data)
                await self._writer.drain()
        except (OSError, TimeoutError):  # a TimeoutError is an OSError too
            self.gone = True
            self._writer.transport.abort()
        self._wait_s -= time.monotonic() - began

    async def begin(self) -> None:
        self.status = 200
        await self.send(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-cache\r\n"
            b"Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
        )

    async def piece(self, data: bytes) -> None:
        if data:
            await self.send(b"%x\r\n%s\r\n" % (len(data), data))

    async def refuse(self, refusal: Refusal) -> None:
        """Tell why there is no reply. If one has begun, it is left without its end, which is
        an error for the client."""
        if self.status:
            return
        self.status = refusal.status
        kind = refusal.outcome
        body = _dump({"error": {"message": refusal.text, "type": kind, "code": kind}})
        head = (
            f"HTTP/1.1 {refusal.status} {_PHRASES[refusal.status]}\r\n"
            f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n"
        )
        await self.send(head.encode() + body)


def tls() -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    return context


async def _open(host: str, port: int) -> StreamPair:
    return await asyncio.open_connection(host, port, ssl=tls(), limit=_LINE)


class Relay:
    """``connector`` is a seam for tests; production goes to the provider."""

    def __init__(
        self,
        settings: Settings,
        log: TextIO,
        *,
        limits: Limits | None = None,
        connector: Connector = _open,
    ) -> None:
        self.settings = settings
        self.limits = limits if limits is not None else Limits()
        self.connector = connector
        self.meter = Meter(settings)
        self._log = log
        self._turn = asyncio.Lock()
        self._open: set[asyncio.Task[None]] = set()
        self._logged = self._untried = self._unlogged = 0
        self._tried = 0
        self._last_try = float("-inf")
        self._end: tuple[Outcome, str, int, str] | None = None  # what ended the run
        self._secrets = [*_forms(settings.api_token), *_forms(settings.account_id)]

    async def listen(self, bind: str, port: int) -> asyncio.Server:
        return await asyncio.start_server(self._accept, bind, port, limit=16384)

    async def stop(self, *, by_itself: bool = False) -> None:
        """End what is still open, and write the last line."""
        still_open = list(self._open)
        for task in still_open:
            task.cancel()
        if still_open:
            await asyncio.wait(still_open, timeout=2)
        end = {"event": "end", "logged": self._logged, "unlogged": self._unlogged}
        self._write({**end, "by_itself": by_itself})

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._open.add(task)
        task.add_done_callback(self._open.discard)
        started = time.monotonic()
        entry = RelayEntry(datetime.now(UTC).isoformat())
        agent = _Agent(writer, self.limits.write_s)
        going_on = self._end is None
        try:
            await self._answer(reader, agent, entry, started)
        except Refusal as refusal:
            entry.outcome, entry.reason = refusal.outcome, refusal.reason
            going_on = self._end is None
            if refusal.outcome in get_args(Ending):
                self._end = (refusal.outcome, refusal.reason, refusal.status, refusal.text)
            await agent.refuse(refusal)
        except asyncio.CancelledError:
            entry.outcome, entry.reason = "stopped", ""
        except Exception:  # its text could hold anything
            entry.outcome, entry.reason = "failed", "internal-error"
            await agent.refuse(Refusal("failed", "", 502, "The relay had an error."))
        finally:
            entry.status = agent.status
            entry.ms = int((time.monotonic() - started) * 1000)
            self._note(entry, ends=going_on and self._end is not None)
            writer.close()
            with contextlib.suppress(OSError, asyncio.CancelledError):
                await writer.wait_closed()

    def _note(self, entry: RelayEntry, *, ends: bool) -> None:
        """Log a request, if it was tried, or ended the run, or is one of the first others."""
        if not entry.tries and not ends:
            self._untried += 1
            if self._untried > MAX_REFUSALS_LOGGED:
                self._unlogged += 1
                return
        self._logged += 1
        self._write(asdict(entry))

    def _write(self, record: dict[str, Any]) -> None:
        self._log.write(json.dumps(record, separators=(",", ":")) + "\n")
        self._log.flush()

    async def _answer(
        self, reader: asyncio.StreamReader, agent: _Agent, entry: RelayEntry, started: float
    ) -> None:
        if len(self._open) > self.limits.connections:
            raise _refuse("busy", 503, "Too many connections at once.")
        try:
            body = await _receive(reader, self.limits)
        except OSError:  # the connection was reset
            raise _refuse("agent-gone", 400, "The connection was closed.") from None
        entry.request_bytes = len(body)
        async with self._turn:  # reading it too: it can take many times the memory of its bytes
            if self._end is not None:
                raise Refusal(*self._end)
            if reader.at_eof():
                raise _refuse("agent-gone", 400, "The connection was closed.")
            request = read_request(body, self.settings.model)
            give_up = time.monotonic() + self.limits.hold_s
            while True:
                try:
                    await self._try(request, agent, entry, started)
                    break
                except Refusal as refusal:
                    if refusal.outcome != "rate":
                        raise
                    pause = self.limits.pause_s * 2 ** (entry.tries - 1)
                    pause = max(pause, entry.retry_after_s or 0)
                    if time.monotonic() + pause > give_up:
                        raise
                    await self._hold(pause, reader, entry)
            if agent.gone:
                entry.reason = "agent-gone"

    async def _hold(self, pause: float, reader: asyncio.StreamReader, entry: RelayEntry) -> None:
        """Wait because the provider has no room, as long as the agent waits as well."""
        began = time.monotonic()
        gone = False
        try:
            async with asyncio.timeout(pause):
                with contextlib.suppress(ConnectionError):
                    while await reader.read(1024):  # no second request is read here either
                        pass
                gone = True
        except TimeoutError:
            pass
        finally:
            entry.held_ms += int((time.monotonic() - began) * 1000)
        if gone:
            raise _refuse("agent-gone", 400, "The connection was closed.")

    async def _try(
        self, request: dict[str, Any], agent: _Agent, entry: RelayEntry, started: float
    ) -> None:
        """Send a request to the provider, if it fits the budget, and pass on what comes back."""
        most_input, most_output = self.meter.allow(request)
        if self._tried >= self.limits.requests:
            raise _used_up("requests")
        await asyncio.sleep(self._last_try + self.limits.gap_s - time.monotonic())
        self._last_try = time.monotonic()
        self._tried += 1
        entry.tries += 1
        sent = {
            **request,
            "max_tokens": most_output,  # deprecated, says the service's page, for the next one
            "max_completion_tokens": most_output,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        reply = _Reply(self.settings.model, most_output)
        entry.counts = "estimate"  # unless it turns out better
        try:
            async with asyncio.timeout(self.limits.total_s):
                await self._pass_on(sent, reply, agent, entry, started)
        except TimeoutError:
            raise Refusal("failed", "too-slow", 502, "The provider took too long.") from None
        except (OSError, EOFError, ValueError, LookupError, asyncio.LimitOverrunError):
            # The answer is not one, or it breaks off (IncompleteReadError is an EOFError).
            raise _broken() from None
        finally:
            self._charge(request, reply, entry, most_input, most_output)
        if reply.finish == "length" and most_output < self.meter.asked_output(request):
            entry.outcome = "cut"
            end = _used_up()
            self._end = (end.outcome, end.reason, end.status, end.text)

    def _charge(
        self,
        request: dict[str, Any],
        reply: _Reply,
        entry: RelayEntry,
        most_input: int,
        most_output: int,
    ) -> None:
        """Take what the request used from the budget, whatever became of it."""
        if entry.counts == "none":
            return
        counted = reply.usage is not None and reply.finish is not None and reply.done
        if counted and reply.usage is not None:
            entry.counts = "provider"
            entry.input_tokens, entry.output_tokens, entry.cached_tokens = reply.usage
        else:
            # An error instead of a reply: the request may have been read, but nothing was said.
            unanswered = entry.upstream_status not in (0, 200)
            # A reply that ran on past its limit shows that the limit was not kept. Then the most
            # it could have used of what came is a token for each byte.
            output = reply.written if reply.too_long else most_output
            entry.input_tokens, entry.output_tokens = most_input, 0 if unanswered else output
        self.meter.charge(request, entry.input_tokens, entry.output_tokens, counted=counted)

    async def _pass_on(
        self,
        request: dict[str, Any],
        reply: _Reply,
        agent: _Agent,
        entry: RelayEntry,
        started: float,
    ) -> None:
        body = _dump(request)
        head = (
            f"POST /client/v4/accounts/{self.settings.account_id}/ai/v1/chat/completions"
            f" HTTP/1.1\r\nHost: {HOST}\r\nAuthorization: Bearer {self.settings.api_token}\r\n"
            "Content-Type: application/json\r\nAccept: text/event-stream\r\n"
            "Accept-Encoding: identity\r\nUser-Agent: agent-tryout-relay\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
        )
        try:
            async with asyncio.timeout(self.limits.connect_s):
                reader, writer = await self.connector(HOST, PORT)
        except (OSError, TimeoutError):
            entry.counts = "none"  # nothing was sent
            raise Refusal("failed", "no-connection", 502, "The provider is not there.") from None
        try:
            async with asyncio.timeout(self.limits.first_s):
                writer.write(head.encode() + body)
                await writer.drain()
                status, headers = await _head(reader)
            entry.upstream_status = status
            pieces = _pieces(reader, headers, self.limits.idle_s)
            if status != 200 or "text/event-stream" not in headers.get("content-type", ""):
                entry.retry_after_s = _seconds(headers.get("retry-after", ""))
                await self._read_refusal(status, pieces, entry)
            await agent.begin()
            await self._stream(pieces, reply, agent, entry, started)
        finally:
            entry.model = reply.model if entry.upstream_status == 200 else ""
            writer.close()

    async def _read_refusal(
        self, status: int, pieces: AsyncIterator[bytes], entry: RelayEntry
    ) -> None:
        body = b""
        with contextlib.suppress(OSError, EOFError, ValueError, asyncio.LimitOverrunError):
            async for piece in pieces:
                body += piece
                if len(body) > 65536:
                    break
        entry.upstream_code = _code(body)
        refusal = _refused_by_provider(status, entry.upstream_code, body)
        if refusal.outcome != "failed" or 300 <= status < 400:
            entry.counts = "none"  # the model never saw the request
        raise refusal

    async def _stream(
        self,
        pieces: AsyncIterator[bytes],
        reply: _Reply,
        agent: _Agent,
        entry: RelayEntry,
        started: float,
    ) -> None:
        """Pass the reply on, line by line, until it is over, reports an error or holds a
        secret. If the agent is gone it is still read, for the counts."""
        rest = b""
        async for piece in pieces:
            entry.reply_bytes += len(piece)
            if entry.reply_bytes > self.limits.reply_bytes or len(rest) > _LINE:
                raise Refusal("failed", "too-big", 502, "The reply is too long.")
            *lines, rest = (rest + piece).split(b"\n")
            passed = b""
            error: Any = None
            withheld = False
            for line in lines:
                value = reply.read(line)
                error = value if reply.error else None
                withheld = not error and self._holds_a_secret(line, value)
                if error or withheld or reply.too_long:
                    break
                passed += line + b"\n"
            if passed and entry.first_ms is None:
                entry.first_ms = int((time.monotonic() - started) * 1000)
            await agent.piece(passed)
            if withheld:
                raise Refusal("withheld", "", 502, "The reply was stopped.")
            if error:
                entry.upstream_code = _code(json.dumps(error).encode())
                raise _refused_by_provider(200, entry.upstream_code, b"")
            if reply.too_long:
                raise Refusal("failed", "too-long", 502, "The reply is too long.")
        if not reply.done:
            raise _broken()
        entry.outcome = "answered"
        await agent.send(b"0\r\n\r\n")

    def _holds_a_secret(self, line: bytes, value: Any) -> bool:
        """Whether a line of a reply holds the key or the account ID. It is also looked at as
        what it says, in which no character is written in another way. Other ways of writing it
        pass: in base32, backwards, or in pieces over several lines. That is accepted: the model
        is never shown the key, so only the provider could send it, and it has the key already."""
        said = json.dumps(value, ensure_ascii=False).encode("utf-8", "replace")
        seen = b"\n".join((line, line.lower(), said, said.lower()))
        return any(form in seen for form in self._secrets)


# --- Running it in its container ---


def own_address() -> str:
    """The address on the run's own network, the only one there is when the container starts. It
    is connected to the outside afterwards, and nothing there can reach the relay."""
    return socket.gethostbyname(socket.gethostname())


def settings_from_environment() -> Settings:
    try:
        account, token, model, limits = (
            os.environ[f"TRYOUT_RELAY_{name}"]
            for name in ("ACCOUNT_ID", "API_TOKEN", "MODEL", "LIMITS")
        )
        budget_input, budget_output, output = (int(part) for part in limits.split(","))
    except (KeyError, ValueError):
        raise SystemExit("the relay needs an account, a token, a model and limits") from None
    return Settings(account, token, model, budget_input, budget_output, output)


def lasts_from_environment() -> int:
    try:
        return int(os.environ["TRYOUT_RELAY_LASTS_S"])
    except (KeyError, ValueError):
        raise SystemExit("the relay needs to know how long it may last") from None


async def serve(settings: Settings, bind: str, port: int, log: TextIO, lasts_s: float) -> None:
    """Serve until SIGTERM, or for ``lasts_s`` seconds by the clock on the wall."""
    end = time.time() + lasts_s
    stop = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    relay = Relay(settings, log)
    server = await relay.listen(bind, port)
    print(f"relay listening on {bind}:{port}", file=sys.stderr, flush=True)
    # Looked at every second: a timer of the loop stands still while the computer sleeps.
    while not stop.is_set() and time.time() < end:
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(1):
                await stop.wait()
    server.close()  # not awaited: that would wait for the connections to close
    await relay.stop(by_itself=not stop.is_set())


def relay_image() -> str:
    """Build (or reuse) ``tryout/relay:<sha12 of relay.py + Dockerfile>``."""
    from tryout.sandbox import docker

    root = Path(__file__).resolve().parents[3]
    return docker.script_image("tryout/relay", Path(__file__), root / "docker/relay.Dockerfile")


if __name__ == "__main__":
    settings, lasts_s = settings_from_environment(), lasts_from_environment()
    asyncio.run(serve(settings, own_address(), LISTEN_PORT, sys.stdout, lasts_s))
