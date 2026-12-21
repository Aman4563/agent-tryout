"""A CONNECT-only allowlist egress proxy. No TLS interception.

This file is copied alone into the egress image, so module-level imports are standard
library only. Run it as ``python -m tryout.sandbox.egress`` or ``python egress.py``; it reads
``TRYOUT_ALLOW`` (comma list), ``TRYOUT_EGRESS_MODE`` (``enforce`` or ``log-only``) and
``TRYOUT_EGRESS_PORTS`` (default ``443``), listens on 0.0.0.0:3128 and writes one JSON line
per connection to stdout.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import ipaddress
import json
import os
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, TextIO

Mode = Literal["enforce", "log-only"]
Decision = Literal["allow", "deny"]

LISTEN_PORT = 3128
_HEADER_LIMIT = 16384
_HEADER_TIMEOUT_S = 30.0
_CONNECT_TIMEOUT_S = 30.0
_CHUNK = 65536


@dataclass(frozen=True)
class ProxyEntry:
    """One connection, as logged when it closed."""

    ts: str
    host: str
    port: int
    decision: Decision
    reason: str
    bytes_up: int
    bytes_down: int
    ms: int


def read_proxy_log(text: str) -> list[ProxyEntry]:
    """Parse the proxy's JSON lines. Lines that are not JSON objects are skipped."""
    entries: list[ProxyEntry] = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            raw = json.loads(line)
        except ValueError:
            continue
        entries.append(
            ProxyEntry(
                ts=str(raw["ts"]),
                host=str(raw["host"]),
                port=int(raw["port"]),
                decision=raw["decision"],
                reason=str(raw["reason"]),
                bytes_up=int(raw["bytes_up"]),
                bytes_down=int(raw["bytes_down"]),
                ms=int(raw["ms"]),
            )
        )
    return entries


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _listed(host: str, allow: frozenset[str]) -> bool:
    for entry in allow:
        entry = entry.lower()
        if entry.startswith("*."):
            suffix = entry[1:]  # ".example.com"
            if host.endswith(suffix) and len(host) > len(suffix):
                return True
        elif host == entry:
            return True
    return False


def decide(
    host: str, port: int, allow: frozenset[str], ports: frozenset[int], mode: Mode
) -> tuple[Decision, str]:
    """The allowlist rule: lower-cased exact host, ``*.`` suffix on a dot boundary only,
    IP literals only when listed exactly, and the port must be in ``ports``."""
    if mode not in ("enforce", "log-only"):
        raise ValueError(f"unknown egress mode: {mode!r}")
    host = host.lower()
    if port not in ports:
        verdict = "port-not-allowed"
    elif _is_ip(host):
        verdict = "listed" if host in {a.lower() for a in allow} else "ip-literal"
    else:
        verdict = "listed" if _listed(host, allow) else "not-listed"
    if verdict == "listed":
        return "allow", "listed"
    if mode == "log-only":
        return "allow", f"log-only:{verdict}"
    return "deny", verdict


def _split_target(target: str) -> tuple[str, int]:
    if target.startswith("["):  # [v6]:port
        host, _, rest = target[1:].partition("]")
        port_text = rest.removeprefix(":")
    else:
        host, _, port_text = target.rpartition(":")
    if not host or not port_text.isdigit():
        raise ValueError(target)
    port = int(port_text)
    if not 0 < port < 65536:
        raise ValueError(target)
    return host.lower(), port


def _host_of_url(target: str) -> tuple[str, int]:
    scheme, _, rest = target.partition("://")
    authority = rest.split("/", 1)[0].rsplit("@", 1)[-1]
    default = 443 if scheme.lower() == "https" else 80
    try:
        return _split_target(authority)
    except ValueError:
        return authority.lower(), default


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> int:
    total = 0
    try:
        while data := await reader.read(_CHUNK):
            writer.write(data)
            await writer.drain()
            total += len(data)
    except (ConnectionError, OSError):
        pass
    finally:
        with contextlib.suppress(OSError, RuntimeError):
            if writer.can_write_eof():
                writer.write_eof()
    return total


async def _respond(writer: asyncio.StreamWriter, status: str, extra: str = "") -> None:
    writer.write(
        f"HTTP/1.1 {status}\r\n{extra}Content-Length: 0\r\nConnection: close\r\n\r\n".encode()
    )
    with contextlib.suppress(ConnectionError, OSError):
        await writer.drain()


async def _handle(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    allow: frozenset[str],
    ports: frozenset[int],
    mode: Mode,
    log: TextIO,
) -> None:
    started = time.monotonic()
    ts = datetime.now(UTC).isoformat()
    host, port, decision, reason = "", 0, "deny", "bad-request"
    up = down = 0
    upstream: asyncio.StreamWriter | None = None
    try:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), _HEADER_TIMEOUT_S)
            method, target, _version = head.split(b"\r\n", 1)[0].decode("latin-1").split(" ")
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError, ValueError):
            await _respond(writer, "400 Bad Request")
            return
        if method.upper() != "CONNECT":
            host, port = _host_of_url(target)
            reason = "method-not-allowed"
            await _respond(writer, "405 Method Not Allowed", "Allow: CONNECT\r\n")
            return
        try:
            host, port = _split_target(target)
        except ValueError:
            await _respond(writer, "400 Bad Request")
            return
        decision, reason = decide(host, port, allow, ports, mode)
        if decision == "deny":
            await _respond(writer, "403 Forbidden")
            return
        try:
            up_reader, upstream = await asyncio.wait_for(
                asyncio.open_connection(host, port), _CONNECT_TIMEOUT_S
            )
        except (OSError, TimeoutError) as exc:
            reason = f"{reason};upstream-error:{type(exc).__name__}"
            await _respond(writer, "502 Bad Gateway")
            return
        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await writer.drain()
        up, down = await asyncio.gather(_pipe(reader, upstream), _pipe(up_reader, writer))
    except (ConnectionError, OSError):
        pass
    finally:
        for stream in (upstream, writer):
            if stream is not None:
                stream.close()
                with contextlib.suppress(ConnectionError, OSError):
                    await stream.wait_closed()
        record = {
            "ts": ts,
            "host": host,
            "port": port,
            "decision": decision,
            "reason": reason,
            "bytes_up": up,
            "bytes_down": down,
            "ms": int((time.monotonic() - started) * 1000),
        }
        log.write(json.dumps(record, separators=(",", ":")) + "\n")
        log.flush()


async def start_connect_server(
    bind: str,
    port: int,
    allow: frozenset[str],
    ports: frozenset[int],
    mode: Mode,
    log: TextIO,
) -> asyncio.Server:
    """Start listening and return the server (port 0 picks a free port)."""
    if mode not in ("enforce", "log-only"):
        raise ValueError(f"unknown egress mode: {mode!r}")

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await _handle(reader, writer, allow, ports, mode, log)

    return await asyncio.start_server(handler, bind, port, limit=_HEADER_LIMIT)


async def serve_connect(
    bind: str,
    port: int,
    allow: frozenset[str],
    ports: frozenset[int],
    mode: Mode,
    log: TextIO,
) -> None:
    server = await start_connect_server(bind, port, allow, ports, mode, log)
    print(f"egress listening on {bind}:{port} mode={mode}", file=sys.stderr, flush=True)
    async with server:
        await server.serve_forever()


def _env_set(name: str) -> frozenset[str]:
    return frozenset(p.strip().lower() for p in os.environ.get(name, "").split(",") if p.strip())


def main() -> None:
    raw_mode = os.environ.get("TRYOUT_EGRESS_MODE", "enforce")
    if raw_mode == "enforce":
        mode: Mode = "enforce"
    elif raw_mode == "log-only":
        mode = "log-only"
    else:
        raise SystemExit(f"TRYOUT_EGRESS_MODE must be enforce or log-only, not {raw_mode!r}")
    ports = frozenset(int(p) for p in _env_set("TRYOUT_EGRESS_PORTS") or {"443"})
    allow = _env_set("TRYOUT_ALLOW")
    asyncio.run(serve_connect("0.0.0.0", LISTEN_PORT, allow, ports, mode, sys.stdout))  # noqa: S104


# Image build (host side only; imports tryout lazily so the image needs only this file).


def _source_root() -> Path:
    return Path(__file__).resolve().parents[3]


def egress_image() -> str:
    """Build (or reuse) ``tryout/egress:<sha12 of egress.py + Dockerfile>``."""
    from tryout.sandbox import docker

    script = Path(__file__).resolve()
    dockerfile = _source_root() / "docker" / "egress.Dockerfile"
    digest = hashlib.sha256(script.read_bytes() + b"\0" + dockerfile.read_bytes()).hexdigest()
    tag = f"tryout/egress:{digest[:12]}"
    if docker.run(["image", "inspect", tag], check=False).returncode == 0:
        return tag
    with tempfile.TemporaryDirectory() as context:
        (Path(context) / "egress.py").write_bytes(script.read_bytes())
        docker.run(
            ["build", "-q", "-t", tag, "-f", str(dockerfile), context],
            timeout=20 * 60,
        )
    return tag


if __name__ == "__main__":
    main()
