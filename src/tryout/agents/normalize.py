"""What OpenCode's own log tells about a run, as the project's events.

OpenCode tells its work twice: in lines on stdout while it works, and in the export of its
sessions afterwards. Only the export has the reasoning, the work of subagents and a call that was
going on when the run was cut off. Only the lines are left if no export could be made. So both are
read, and what is in both is taken once, by its id.

The agent works on the machine that writes this log, so anything can be in it. What reads as part
of a log is kept. Where the log cannot be read to its end, because it is longer or fuller than any
real one, damaged, cut off, or lacks the export or a subagent's session, a ``log_incomplete`` event
says so: then what was not seen is not known, and a person looks at the run.

Only where the harness stopped the agent at a limit is a last line without its end no such flaw: a
``log_cut`` event tells of it. An agent that runs into a limit on purpose to hide a line gains
nothing by it, as it could have left that line out, or written anything else into this log. Only
the hidden tests can make a result a solved one, and the logs of the relay and the proxy are out of
the agent's reach.
"""

from __future__ import annotations

import json
import posixpath
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any, Literal

from tryout.agents.base import RawArtifacts
from tryout.sandbox.container import WORKSPACE
from tryout.schema import EditChange, Event, ToolKind, clip

CANONICAL_TOOLS: dict[str, dict[str, ToolKind]] = {
    "opencode": {
        "bash": "shell",
        "read": "read",
        "edit": "edit",
        "write": "edit",
        "apply_patch": "edit",
        "glob": "search",
        "grep": "search",
        "webfetch": "web",
        "websearch": "web",
        "codesearch": "web",
        "task": "subagent",
        "todowrite": "other",
        "skill": "other",
    }
}
_TOOLS = CANONICAL_TOOLS["opencode"]
_UNREAD = "invalid"  # what OpenCode calls instead of a tool it does not have or cannot read
_ORDER = ("system", "thinking", "assistant", "tool_call", "tool_result", "error")  # at one time

# Above any real run: its relay takes 1,000 requests, which can tell the model about 6 MB of text at
# most, and OpenCode writes that down up to three times. Not higher, because JSON of small pieces
# takes 25 times as much memory once it is read.
_MOST_PARTS, _MOST_SESSIONS = 20_000, 1_000
_LONGEST = 32 << 20  # bytes of the lines, and of an export
_MOST_ERRORS = 100  # different ones; a real run has a few

_FULL = "OpenCode's log has more entries than any real run."
_LINES_LONG = "OpenCode's lines are too long to be read to their end."
_LINES_BROKEN = "OpenCode's lines are damaged or cut off."
_CUT = "OpenCode was stopped at a limit, in the middle of a line."
_EXPORT_LONG = "OpenCode's export is too long to be read to its end."
_EXPORT_BROKEN = "OpenCode's export is damaged or cut off."
_NO_EXPORT = "OpenCode's export is missing."
_NO_SUBAGENT = "OpenCode's export lacks the work of a subagent."
_STATES = ("pending", "running", "completed", "error")  # of a tool call

Json = dict[str, Any]


@dataclass(frozen=True)
class Log:
    events: list[Event]
    used: tuple[int, int] | None  # input and output tokens; None: some of them are not told
    complete: bool  # read to its end
    models: list[str]
    failed: bool  # the agent's own session ended with an error


@dataclass
class _Reply:
    """One reply of the model. When OpenCode has to ask again, it goes on in the same one."""

    at: float  # when it began, as far as the log tells; times are milliseconds since 1970
    acted: list[float] = field(default_factory=list)  # when its texts and its calls began
    thought: float | None = None  # when its last thought ended
    text: list[str] = field(default_factory=list)
    tokens: tuple[int, int] | None = None
    summary: bool = False  # OpenCode asked for it, to shorten the history


def _object(value: Any) -> Json:
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> str | None:
    """A text as UTF-8 can hold it: JSON can spell half a character."""
    return value.encode("utf-8", "replace").decode() if isinstance(value, str) else None


def _time(value: Any) -> float | None:
    return float(value) if type(value) in (int, float) and 0 < value < 1 << 42 else None


def _tokens(told: Json) -> tuple[int, int] | None:
    """What went in, from the cache or not, and what came out, with the reasoning."""
    cache = _object(told.get("cache"))
    counts: list[Any] = [told.get("input"), cache.get("read"), cache.get("write")]
    counts += [told.get("output"), told.get("reasoning")]
    if any(type(count) is not int or not 0 <= count < 1 << 40 for count in counts):
        return None
    return sum(counts[:3]), sum(counts[3:])


def _event(
    kind: Literal[
        "system",
        "thinking",
        "assistant",
        "tool_call",
        "tool_result",
        "error",
        "log_incomplete",
        "log_cut",
    ],
    given: str | None = None,
    said: str | None = None,
    **more: Any,
) -> Event:
    input_, input_sha = (None, None) if given is None else clip(given)
    output, output_sha = (None, None) if said is None else clip(said)
    blank = dict.fromkeys(("tool", "raw_tool", "exit_code", "tokens"))
    return Event(
        t=0.0, kind=kind, input=input_, input_sha256=input_sha, output=output,
        output_sha256=output_sha, **{**blank, "is_error": False, **more},
    )  # fmt: skip


def _asked(tool: str, asked: Json) -> str:
    """What a call asked for. A command stands for itself, without the agent's words about it."""
    if tool == "bash":
        asked = {name: value for name, value in asked.items() if name != "description"}
        if [*asked] == ["command"] and isinstance(asked["command"], str):
            return asked["command"]
    return json.dumps(asked, sort_keys=True, ensure_ascii=False)


def _change(tool: str, asked: Json, told: Json) -> EditChange | None:
    """What an edit replaced, in the words of its call. What was in a file that was written over
    is not told."""
    if tool == "edit":
        old, new = _text(asked.get("oldString")), _text(asked.get("newString"))
    elif tool == "write" and told.get("exists") is False:
        old, new = "", _text(asked.get("content"))
    else:
        return None
    path = _text(asked.get("filePath"))
    if path is None or old is None or new is None:
        return None
    place = posixpath.normpath(posixpath.join(WORKSPACE, path)).removeprefix(f"{WORKSPACE}/")
    return EditChange(path=place, old_sha256=clip(old)[1], new_sha256=clip(new)[1])


class _Reader:
    def __init__(self, exported: set[str]) -> None:
        self._exported = exported  # the sessions whose work is in the export
        self._found: list[tuple[float, Event]] = []
        self._parts: set[str] = set()
        self._replies: dict[str, _Reply] = {}
        self._errors: set[tuple[str | None, str]] = set()
        self._flaws: dict[str, None] = {}  # why it cannot be read to its end, in the order found
        self._room = _MOST_PARTS  # for the lines; the export then has as much for itself
        self._models: list[str] = []
        self._begun = self._failed = False
        self.cut = False  # the last line lacks its end, because the harness stopped the agent

    def flaw(self, why: str) -> None:
        self._flaws[why] = None

    def line(self, line: Json) -> None:
        """A line of stdout. It is about the main session, and only what is over is printed."""
        at, part = _time(line.get("timestamp")), _object(line.get("part"))
        if at is None:
            self.flaw(_LINES_BROKEN)
        elif line.get("type") == "error":
            self._error(line.get("sessionID"), line.get("error"), at, main=True)
        elif not part.get("synthetic"):
            self._part(part, at, _LINES_BROKEN)
        elif self._replies and _object(part.get("metadata")).get("compaction_continue"):
            next(reversed(self._replies.values())).summary = True  # it goes on after a summary

    def sessions(self, sessions: list[Json]) -> None:
        self._room = _MOST_PARTS
        if all(_object(session.get("info")).get("parentID") is not None for session in sessions):
            self.flaw(_NO_EXPORT)  # not the agent's own session, at least
        for session in sessions:
            self._session(session)

    def _session(self, session: Json) -> None:
        main = not self._begun and _object(session.get("info")).get("parentID") is None
        messages = session.get("messages")
        if not isinstance(messages, list):
            self.flaw(_EXPORT_BROKEN)
            return
        for message in messages:
            info, parts = _object(_object(message).get("info")), _object(message).get("parts")
            at = _time(_object(info.get("time")).get("created"))
            if at is None or not isinstance(parts, list):
                self.flaw(_EXPORT_BROKEN)
                continue
            parts = [_object(part) for part in parts]
            if info.get("role") == "assistant":
                self._message(info, parts, at, main)
            elif main and not self._begun:
                self._begun = True
                texts = [_text(part.get("text")) for part in parts if not part.get("synthetic")]
                self._found.append((at, _event("system", given="\n".join(filter(None, texts)))))

    def _message(self, info: Json, parts: list[Json], at: float, main: bool) -> None:
        for part in parts:
            self._part(part, at, _EXPORT_BROKEN)
        if info.get("error"):
            self._error(info.get("sessionID"), info["error"], at, main)
        reply = self._replies.get(_text(info.get("id")) or "")
        if reply is not None:
            reply.summary = info.get("summary") is True
            model = _text(info.get("modelID"))
            if model and model not in self._models and len(self._models) < 10:
                self._models.append(model[:200])

    def _error(self, session: Any, error: Any, at: float, main: bool) -> None:
        self._failed = self._failed or main
        name, about = _object(error).get("name"), _object(_object(error).get("data"))
        said = ": ".join(filter(None, (_text(name), _text(about.get("message"))))) or "unknown"
        if (_text(session), said) not in self._errors:
            if len(self._errors) >= _MOST_ERRORS:
                self.flaw(_FULL)
                return
            self._errors.add((_text(session), said))
            self._found.append((at, _event("error", said=said, is_error=True)))

    def _part(self, part: Json, at: float, broken: str) -> None:
        """``at`` is when it was printed or its message was made, for a part without a time."""
        name, message = _text(part.get("id")), _text(part.get("messageID"))
        if name is None or message is None:
            self.flaw(broken)
            return
        if name in self._parts:
            return
        if not self._room:
            self.flaw(_FULL)
            return
        self._room -= 1
        self._parts.add(name)
        reply = self._replies.setdefault(message, _Reply(at))
        kind, text, times = part.get("type"), _text(part.get("text")), _object(part.get("time"))
        start = _time(times.get("start")) or at
        if kind == "tool":
            self._call(name, part, reply, at, broken)
        elif kind == "text" and text:
            reply.acted.append(start)
            reply.text.append(text)
        elif kind == "reasoning" and text:
            reply.thought = _time(times.get("end")) or start
            self._found.append((start, _event("thinking", said=text)))
        elif kind == "step-finish":
            reply.tokens = _tokens(_object(part.get("tokens")))

    def _call(self, name: str, part: Json, reply: _Reply, at: float, broken: str) -> None:
        state = _object(part.get("state"))
        status, told = state.get("status"), _object(state.get("metadata"))
        if status not in _STATES:
            self.flaw(broken)
        if status not in ("running", "completed", "error") or "raw" in state:
            return  # the reply ended in the middle of it, so it was never made
        times = _object(state.get("time"))
        start = _time(times.get("start")) or at
        end = max(start, _time(times.get("end")) or start)
        reply.acted.append(start)

        raw, asked = (_text(part.get("tool")) or "")[:100], _object(state.get("input"))
        given = _text(_asked(raw, asked))
        kind: ToolKind | None = _TOOLS.get(raw, "other")
        unread = raw == _UNREAD
        if unread:
            # Nothing ran, whatever the call was for. Its arguments are only told if they are the
            # reason. An attempt to use the web is one all the same.
            raw = (_text(asked.get("tool")) or raw)[:100]
            kind = "web" if _TOOLS.get(raw.lower()) == "web" else "other"
            why = _text(asked.get("error")) or ""
            given = given if why.startswith("Invalid input for tool") else None
        child = _text(told.get("sessionId"))
        # A call that failed may have begun no subagent; any other has one.
        delegated = raw == "task" and not unread and (child is not None or status != "error")
        if delegated and child not in self._exported:
            kind = None  # what the subagent did is not known
            self.flaw(_NO_SUBAGENT)
        ended = "exit" not in told or type(told["exit"]) is int  # or it was stopped
        named = {"tool": kind, "raw_tool": raw, "call_id": name}
        change = _change(raw, asked, told) if status == "completed" and not unread else None
        self._found.append((start, _event("tool_call", given=given, edit=change, **named)))
        if status != "running":
            result = _event(
                "tool_result",
                said=_text(state.get("output" if status == "completed" else "error")),
                is_error=status == "error" or unread or not ended,
                exit_code=told.get("exit") if ended else None,
                **named,
            )
            self._found.append((end, result))

    def log(self) -> Log:
        replies = self._replies.values()
        for reply in replies:
            at = min(reply.acted, default=reply.thought or reply.at)
            tokens = reply.tokens[1] if reply.tokens else None
            said = "\n".join(reply.text) or None
            kind: Literal["system", "assistant"] = "system" if reply.summary else "assistant"
            self._found.append((at, _event(kind, said=said, tokens=tokens)))
        self._found.sort(key=lambda found: (found[0], _ORDER.index(found[1].kind)))
        first = self._found[0][0] if self._found else 0
        events = [
            event.model_copy(update={"t": round((at - first) / 1000, 3)})
            for at, event in self._found
        ]
        last = events[-1].t if events else 0.0
        for why in self._flaws:
            marker = _event("log_incomplete", said=why, is_error=True)
            events.append(marker.model_copy(update={"t": last}))
        if self.cut:
            events.append(_event("log_cut", said=_CUT).model_copy(update={"t": last}))
        counts = [reply.tokens for reply in replies if reply.tokens]
        used = sum(count[0] for count in counts), sum(count[1] for count in counts)
        complete = not self._flaws
        # What was cut off can have told of tokens as well.
        whole = complete and not self.cut and bool(self._found) and len(counts) == len(replies)
        return Log(events, used if whole else None, complete, self._models, self._failed)


def _sessions(raw: RawArtifacts) -> tuple[list[Json], list[str]]:
    """The exported sessions, in each file one JSON document after the other, as far as they can
    be read; and why that is not to the end."""
    found: list[Json] = []
    flaws = []
    for path in raw.exports.values():
        with open(path, "rb") as source:
            data = source.read(_LONGEST + 1)
        if len(data) > _LONGEST:
            flaws.append(_EXPORT_LONG)
        text = data[:_LONGEST].decode("utf-8", "replace")
        at = 0
        while (start := text.find("{", at)) >= 0:
            if text[at:start].strip():
                flaws.append(_EXPORT_BROKEN)
            try:
                session, at = json.JSONDecoder().raw_decode(text, start)
            except (ValueError, RecursionError):
                break  # cut off, or no export: what is left is told below
            if len(found) >= _MOST_SESSIONS:
                return found, [*flaws, _FULL]
            found.append(session)
        if text[at:].strip():
            flaws.append(_EXPORT_BROKEN)
    if not found:
        flaws.append(_NO_EXPORT)
    return found, flaws


def _lines(raw: RawArtifacts, reader: _Reader) -> Iterator[Json]:
    left = _LONGEST  # bytes
    with open(raw.native, "rb") as source:
        while line := source.readline(left + 1):
            if len(line) > left:
                reader.flaw(_LINES_LONG)
                return
            left -= len(line)
            if not line.strip():
                continue
            try:
                entry = json.loads(line.decode("utf-8", "replace"))
            except (ValueError, RecursionError):
                entry = None  # the last line can be cut off
            if isinstance(entry, dict):
                yield entry
            elif raw.stopped and not line.endswith(b"\n"):
                reader.cut = True
            else:
                reader.flaw(_LINES_BROKEN)


def read_log(raw: RawArtifacts) -> Log:
    sessions, flaws = _sessions(raw)
    reader = _Reader({str(_object(session.get("info")).get("id")) for session in sessions})
    for line in _lines(raw, reader):
        reader.line(line)
    for why in flaws:
        reader.flaw(why)
    reader.sessions(sessions)
    return reader.log()
