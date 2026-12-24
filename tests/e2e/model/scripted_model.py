"""A stand-in for the hosted model: it replays a fixed list of replies, one for each request.

Nothing here thinks. The replies are written by hand and streamed in the shape Cloudflare's own
tests show for this kind of model: a running ``usage`` in every chunk, the reasoning as
``reasoning_content``, a tool call as a start, pieces of its arguments and a closing chunk of
nulls, then a chunk without choices that has the final counts, then ``[DONE]``. The counts are
made up by a fixed rule (four bytes to a token) unless a step says otherwise.

Standard library only, so that it can run alone in a container:

    python scripted_model.py SCRIPT.json [--port 443 --cert C --key K] [--record FILE]

SCRIPT.json is a list of steps. A step is a reply or a refusal:

    {"reasoning": "...", "text": "...", "tools": [{"name": "read", "arguments": {...}}]}
    {"text": "...", "usage": {"prompt_tokens": 26000}, "finish": "length", "pause_s": 0.1}
    {"text": "...", "usage": null}         a whole reply that says nothing about its counts
    {"status": 429, "code": 3036, "message": "You have used up ..."}
    {"text": "...", "break_after": 3}      the connection breaks after that many chunks
    {"raw": "data: ...\\n\\n"}                 these bytes, as they are
    {"silent_s": 3}                        the connection ends after 3 s without a word

A string instead of an object for ``arguments`` is sent as it is, so it can be broken JSON.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import ssl
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

MODEL = "@cf/zai-org/glm-4.7-flash"
Step = dict[str, Any]


def tokens(text: str) -> int:
    return -(-len(text.encode("utf-8", "surrogatepass")) // 4)


def _pieces(text: str, size: int = 24) -> Iterator[str]:
    for at in range(0, len(text), size):
        yield text[at : at + size]


def chunks(step: Step, prompt: int, serial: int, model: str = MODEL) -> list[dict[str, Any]]:
    """The reply of one step as the objects of its ``data:`` lines."""
    given = step.get("usage") or {}
    done = 0

    def chunk(delta: dict[str, Any] | None, finish: str | None = None) -> dict[str, Any]:
        choice = {"index": 0, "delta": delta, "logprobs": None, "finish_reason": finish}
        return {
            "id": f"chatcmpl-scripted-{serial}",
            "object": "chat.completion.chunk",
            "created": 1766534400,
            "model": step.get("model", model),
            "choices": [] if delta is None else [choice],
            "usage": {
                "prompt_tokens": prompt,
                "completion_tokens": done,
                "total_tokens": prompt + done,
            },
        }

    out = [chunk({"role": "assistant", "content": ""})]
    for field, name in (("reasoning", "reasoning_content"), ("text", "content")):
        for piece in _pieces(step.get(field, "")):
            done += tokens(piece)
            out.append(chunk({name: piece}))
    for index, call in enumerate(step.get("tools", [])):
        arguments = call["arguments"]
        if not isinstance(arguments, str):
            arguments = json.dumps(arguments)
        head = {"id": f"call_{serial}_{index}", "type": "function", "index": index}
        done += tokens(call["name"])
        out.append(chunk({"tool_calls": [{**head, "function": {"name": call["name"]}}]}))
        for piece in _pieces(arguments):
            done += tokens(piece)
            part = {"index": index, "function": {"arguments": piece}}
            out.append(chunk({"tool_calls": [part]}))
        nulls = {"id": None, "type": None, "index": index}
        end = {**nulls, "function": {"name": None, "arguments": ""}}
        out.append(chunk({"tool_calls": [end]}))
    finish = step.get("finish") or ("tool_calls" if step.get("tools") else "stop")
    out.append(chunk({"content": ""}, finish))
    last = chunk(None)
    last["usage"] = {
        "prompt_tokens": prompt,
        "completion_tokens": done,
        "total_tokens": prompt + done,
        "prompt_tokens_details": {"cached_tokens": 0},
        **given,
    }
    if step.get("usage", ()) is None:
        for each in (*out, last):
            del each["usage"]
    return [*out, last]


class ScriptedModel:
    """Serves the steps in order. ``requests`` keeps what was asked, for the test to look at."""

    def __init__(self, steps: list[Step], record: Path | None = None) -> None:
        self.steps = steps
        self.requests: list[dict[str, Any]] = []
        self._record = record

    def _next(self) -> Step:
        at = len(self.requests) - 1
        return self.steps[at] if at < len(self.steps) else {"text": "The script has ended."}

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
            first, *lines = head[:-4].split("\r\n")
            headers = {k.lower(): v.strip() for k, _, v in (line.partition(":") for line in lines)}
            body = await reader.readexactly(int(headers.get("content-length", "0")))
            asked = {"line": first, "headers": headers, "body": json.loads(body or b"null")}
            self.requests.append(asked)
            if self._record is not None:
                with open(self._record, "a", encoding="utf-8") as out:
                    out.write(json.dumps(asked) + "\n")
            await self._reply(writer, self._next(), tokens(body.decode("utf-8", "replace")))
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(ConnectionError, OSError, ssl.SSLError):
                await writer.wait_closed()

    async def _reply(self, writer: asyncio.StreamWriter, step: Step, prompt: int) -> None:
        if "silent_s" in step:
            await asyncio.sleep(step["silent_s"])
            return
        if "status" in step:
            text = step.get("body")
            if text is None:
                error = {"code": step.get("code", 0), "message": step.get("message", "")}
                envelope = {"errors": [error], "success": False, "result": {}, "messages": []}
                text = json.dumps(envelope)
            data = text.encode()
            extra = "".join(f"{k}: {v}\r\n" for k, v in step.get("headers", {}).items())
            writer.write(
                f"HTTP/1.1 {step['status']} Scripted\r\nContent-Type: application/json\r\n"
                f"{extra}Content-Length: {len(data)}\r\n\r\n".encode()
                + data
            )
            await writer.drain()
            return
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
            b"Transfer-Encoding: chunked\r\nCF-Ray: scripted\r\n\r\n"
        )
        if "raw" in step:
            lines = [step["raw"].encode()]
        else:
            serial = len(self.requests)
            objects = chunks(step, prompt, serial)
            lines = [b"data: " + json.dumps(o).encode() + b"\n\n" for o in objects]
            lines.append(b"data: [DONE]\n\n")
        for number, line in enumerate(lines):
            if number == step.get("break_after"):
                writer.transport.abort()
                return
            writer.write(b"%x\r\n%s\r\n" % (len(line), line))
            await writer.drain()
            await asyncio.sleep(step.get("pause_s", 0))
        writer.write(b"0\r\n\r\n")
        await writer.drain()


async def _main(options: argparse.Namespace) -> None:
    steps = json.loads(Path(options.script).read_text(encoding="utf-8"))
    model = ScriptedModel(steps, Path(options.record) if options.record else None)
    context = None
    if options.cert:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(options.cert, options.key)
    server = await asyncio.start_server(
        model.serve,
        "0.0.0.0",  # noqa: S104
        options.port,
        ssl=context,
        limit=1 << 24,
    )
    print(f"scripted model listening on {options.port}", file=sys.stderr, flush=True)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("script")
    parser.add_argument("--port", type=int, default=443)
    parser.add_argument("--cert")
    parser.add_argument("--key")
    parser.add_argument("--record")
    asyncio.run(_main(parser.parse_args()))
