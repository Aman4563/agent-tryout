"""A CONNECT-only allowlist egress proxy. No TLS interception.

This file is copied alone into the egress image, so module-level imports are standard
library only. Run it as ``python -m tryout.sandbox.egress`` or ``python egress.py``; it reads
``TRYOUT_ALLOW`` (comma list), ``TRYOUT_EGRESS_MODE`` (``enforce`` or ``log-only``) and
``TRYOUT_EGRESS_PORTS`` (default ``443``), listens on 0.0.0.0:3128 and writes one JSON line
per connection to stdout: when it closes, or on SIGTERM for those still open.

An allowed name is resolved once by the proxy; if any of its addresses is loopback, private,
link-local, reserved, multicast, unspecified or otherwise non-global (and not listed
exactly), the connection is refused. Otherwise the proxy connects to the checked address,
never to the name, so DNS rebinding can't reach internal services. The client still does
TLS with the original name, since this is a CONNECT tunnel.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import os
import re
import signal
import socket
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, TextIO

Mode = Literal["enforce", "log-only"]
Decision = Literal["allow", "deny"]
StreamPair = tuple[asyncio.StreamReader, asyncio.StreamWriter]
Resolver = Callable[[str, int], Awaitable[list[str]]]
Connector = Callable[[str, int], Awaitable[StreamPair]]
IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

LISTEN_PORT = 3128
_HEADER_LIMIT = 16384
_HEADER_TIMEOUT_S = 30.0
_CONNECT_TIMEOUT_S = 30.0
_CHUNK = 65536
_LOG_HOST_MAX = 253  # escaped characters of the client's host kept in a log line
# At one time. A request that is not finished takes some 25 KB, and a tunnel in which nobody reads
# up to 1.3 MB. The container has 128 MB, and as much swap at most. Without a limit some 8,000
# requests brought the proxy down. That looks like a fault of ours, so the run was made again.
MAX_CONNECTIONS = 64


@dataclass(frozen=True)
class ProxyEntry:
    """One connection, as logged when it closed (or was still open when the proxy stopped:
    ``reason`` then ends in ``;open-at-stop``)."""

    ts: str
    host: str
    port: int
    decision: Decision
    reason: str
    bytes_up: int
    bytes_down: int
    ms: int
    host_len: int  # the host as the client sent it may be longer than the logged ``host``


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
                host_len=int(raw.get("host_len", len(str(raw["host"])))),
            )
        )
    return entries


def _ip(text: str) -> IPAddress | None:
    try:
        return ipaddress.ip_address(text.split("%", 1)[0])  # drop an IPv6 zone index
    except ValueError:
        return None


def _strict_ip(host: str) -> IPAddress | None:
    """An IP literal as the client wrote it: no zone index, no shorthand forms."""
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def valid_hostname(host: str) -> bool:
    """Lower-case LDH labels of 1-63 characters, 253 in all, no trailing dot, and a final
    label that is not all digits (which resolvers would read as an IPv4 shorthand).
    Anything else (NUL, whitespace, ``%``, ``@``, ``\\``, ``_``, non-ASCII) is refused."""
    if not host or len(host) > 253 or not host.isascii():
        return False
    labels = host.split(".")
    if not all(_LABEL.fullmatch(label) for label in labels):
        return False
    return not labels[-1].isdigit()


def _listed_ips(allow: frozenset[str]) -> set[IPAddress]:
    return {ip for ip in map(_ip, allow) if ip is not None}


def address_block(address: str, allow: frozenset[str]) -> str | None:
    """Why the proxy must not connect to ``address``, or None if it may.

    Loopback, private, link-local, reserved, multicast, unspecified and other non-global
    addresses (IPv4, IPv6 and IPv4-mapped IPv6) are refused unless listed exactly.
    """
    ip = _ip(address)
    if ip is None:
        return "not-an-address"
    listed = _listed_ips(allow)
    candidates: list[IPAddress] = [ip]
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        candidates.append(ip.ipv4_mapped)
    if any(candidate in listed for candidate in candidates):
        return None
    for candidate in candidates:
        for category in (
            "unspecified",
            "loopback",
            "link_local",
            "site_local",
            "multicast",
            "private",
            "reserved",
        ):
            if getattr(candidate, f"is_{category}", False):
                return category.replace("_", "-")
        if not candidate.is_global:
            return "non-global"
    return None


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
    ip = _strict_ip(host)
    if ip is None and not valid_hostname(host):
        return "deny", "invalid-host"  # in log-only mode too: never resolve such a name
    if port not in ports:
        verdict = "port-not-allowed"
    elif ip is not None:
        verdict = "listed" if ip in _listed_ips(allow) else "ip-literal"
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


def _log_host(host: str) -> str:
    """The host clipped so its JSON-escaped form stays within ``_LOG_HOST_MAX`` characters:
    a client can't grow the log by sending long or control-character hosts."""
    kept: list[str] = []
    size = 0
    for char in host:
        width = len(json.dumps(char)) - 2
        if size + width > _LOG_HOST_MAX:
            break
        kept.append(char)
        size += width
    return "".join(kept)


@dataclass
class _Count:
    """The bytes one direction forwarded so far, readable while the tunnel is open."""

    total: int = 0


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, count: _Count) -> None:
    try:
        while data := await reader.read(_CHUNK):
            writer.write(data)
            count.total += len(data)
            await writer.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        with contextlib.suppress(OSError, RuntimeError):
            if writer.can_write_eof():
                writer.write_eof()


async def _respond(writer: asyncio.StreamWriter, status: str, extra: str = "") -> None:
    writer.write(
        f"HTTP/1.1 {status}\r\n{extra}Content-Length: 0\r\nConnection: close\r\n\r\n".encode()
    )
    with contextlib.suppress(ConnectionError, OSError):
        await writer.drain()


async def resolve(host: str, port: int) -> list[str]:
    """Every address ``host`` resolves to, once, in resolver order."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses: list[str] = []
    for *_, sockaddr in infos:
        address = str(sockaddr[0])
        if address not in addresses:
            addresses.append(address)
    return addresses


async def _open(host: str, port: int) -> StreamPair:
    return await asyncio.open_connection(host, port)


async def _handle(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    allow: frozenset[str],
    ports: frozenset[int],
    mode: Mode,
    log: TextIO,
    resolver: Resolver,
    connector: Connector,
    busy: bool,
) -> None:
    started = time.monotonic()
    ts = datetime.now(UTC).isoformat()
    host, port, decision, reason = "", 0, "deny", "bad-request"
    up, down = _Count(), _Count()
    upstream: asyncio.StreamWriter | None = None
    try:
        if busy:
            reason = "too-many-connections"
            await _respond(writer, "503 Service Unavailable")
            return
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
            bad = reason == "invalid-host"
            await _respond(writer, "400 Bad Request" if bad else "403 Forbidden")
            return
        # Resolve once, check every address, then connect to a checked address, never
        # the name: a second lookup could be rebound to an internal address.
        if _strict_ip(host) is not None:
            addresses = [host]
        else:
            try:
                addresses = await asyncio.wait_for(resolver(host, port), _CONNECT_TIMEOUT_S)
            except (OSError, TimeoutError, ValueError) as exc:  # UnicodeError is a ValueError
                decision, reason = "deny", f"{reason};dns-error:{type(exc).__name__}"
                await _respond(writer, "502 Bad Gateway")
                return
        blocked = [(a, why) for a in addresses if (why := address_block(a, allow)) is not None]
        if blocked or not addresses:
            address, why = blocked[0] if blocked else ("none", "no-address")
            decision, reason = "deny", f"blocked-address:{why}:{address}"
            await _respond(writer, "403 Forbidden")
            return
        up_reader: asyncio.StreamReader | None = None
        error = "none"
        for address in addresses:
            try:
                up_reader, upstream = await asyncio.wait_for(
                    connector(address, port), _CONNECT_TIMEOUT_S
                )
                break
            except (OSError, TimeoutError) as exc:
                error = type(exc).__name__
        if up_reader is None or upstream is None:
            reason = f"{reason};upstream-error:{error}"
            await _respond(writer, "502 Bad Gateway")
            return
        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await writer.drain()
        await asyncio.gather(_pipe(reader, upstream, up), _pipe(up_reader, writer, down))
    except (ConnectionError, OSError):
        pass
    except asyncio.CancelledError:
        reason = f"{reason};open-at-stop"
        raise
    except Exception as exc:
        # Never log an unexpected failure as an allowed connection.
        decision, reason = "deny", f"{reason};internal-error:{type(exc).__name__}"
        await _respond(writer, "502 Bad Gateway")
    finally:
        # Logged before anything is awaited: closing waits for a far end that may not read.
        record = {
            "ts": ts,
            "host": _log_host(host),
            "host_len": len(host),
            "port": port,
            "decision": decision,
            "reason": reason,
            "bytes_up": up.total,
            "bytes_down": down.total,
            "ms": int((time.monotonic() - started) * 1000),
        }
        log.write(json.dumps(record, separators=(",", ":")) + "\n")
        log.flush()
        for stream in (upstream, writer):
            if stream is not None:
                stream.close()
                with contextlib.suppress(ConnectionError, OSError):
                    await stream.wait_closed()


async def start_connect_server(
    bind: str,
    port: int,
    allow: frozenset[str],
    ports: frozenset[int],
    mode: Mode,
    log: TextIO,
    *,
    resolver: Resolver = resolve,
    connector: Connector = _open,
    connections: set[asyncio.Task[None]] | None = None,
) -> asyncio.Server:
    """Start listening and return the server (port 0 picks a free port). The task of each
    open connection is kept in ``connections``, if given. One over ``MAX_CONNECTIONS`` is turned
    down before it is read.

    ``resolver`` and ``connector`` are seams for tests; production uses DNS and TCP.
    """
    if mode not in ("enforce", "log-only"):
        raise ValueError(f"unknown egress mode: {mode!r}")

    still_open = set() if connections is None else connections

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        still_open.add(task)
        task.add_done_callback(still_open.discard)
        busy = len(still_open) > MAX_CONNECTIONS
        await _handle(reader, writer, allow, ports, mode, log, resolver, connector, busy)

    return await asyncio.start_server(handler, bind, port, limit=_HEADER_LIMIT)


async def serve_connect(
    bind: str,
    port: int,
    allow: frozenset[str],
    ports: frozenset[int],
    mode: Mode,
    log: TextIO,
) -> None:
    """Serve until SIGTERM, then log every connection still open and return."""
    stop = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    connections: set[asyncio.Task[None]] = set()
    server = await start_connect_server(
        bind, port, allow, ports, mode, log, connections=connections
    )
    print(f"egress listening on {bind}:{port} mode={mode}", file=sys.stderr, flush=True)
    await stop.wait()
    server.close()  # not awaited: that would wait for the connections to close
    still_open = list(connections)
    for task in still_open:
        task.cancel()
    if still_open:
        await asyncio.wait(still_open, timeout=1)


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

    dockerfile = _source_root() / "docker" / "egress.Dockerfile"
    return docker.script_image("tryout/egress", Path(__file__).resolve(), dockerfile)


if __name__ == "__main__":
    main()
