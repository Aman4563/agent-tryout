import asyncio
import io
import json
from collections.abc import Awaitable, Callable

import pytest

from tryout.sandbox import egress
from tryout.sandbox.egress import ProxyEntry, decide, read_proxy_log

Handler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]


async def _echo(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    while data := await reader.read(4096):
        writer.write(b"echo:" + data)
        await writer.drain()
    writer.close()


async def _with_proxy(
    allow: frozenset[str],
    ports: frozenset[int] | None,
    mode: str,
    client: Callable[[int, int], Awaitable[bytes]],
) -> tuple[bytes, list[ProxyEntry]]:
    upstream = await asyncio.start_server(_echo, "127.0.0.1", 0)
    up_port = upstream.sockets[0].getsockname()[1]
    log = io.StringIO()
    proxy = await egress.start_connect_server(
        "127.0.0.1",
        0,
        allow,
        ports if ports is not None else frozenset({up_port}),
        mode,  # type: ignore[arg-type]
        log,
    )
    proxy_port = proxy.sockets[0].getsockname()[1]
    try:
        reply = await asyncio.wait_for(client(proxy_port, up_port), 10)
        for _ in range(50):  # the log line is written when the proxy side closes
            if log.getvalue():
                break
            await asyncio.sleep(0.02)
    finally:
        proxy.close()
        upstream.close()
        await proxy.wait_closed()
        await upstream.wait_closed()
    return reply, read_proxy_log(log.getvalue())


def _connect(
    host: str, payload: bytes = b"hello", port: int | None = None
) -> Callable[[int, int], Awaitable[bytes]]:
    async def run(proxy_port: int, up_port: int) -> bytes:
        reader, writer = await asyncio.open_connection("127.0.0.1", proxy_port)
        target = f"{host}:{port if port is not None else up_port}"
        # The payload follows the request at once, as a TLS ClientHello would.
        writer.write(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode() + payload)
        await writer.drain()
        head = await reader.readuntil(b"\r\n\r\n")
        body = b""
        if head.startswith(b"HTTP/1.1 200"):
            body = await reader.readexactly(len(b"echo:") + len(payload))
        writer.close()
        return head + body

    return run


def test_connect_allowed_host_splices_bytes() -> None:
    reply, log = asyncio.run(
        _with_proxy(frozenset({"localhost"}), None, "enforce", _connect("localhost"))
    )
    assert reply.startswith(b"HTTP/1.1 200 Connection established\r\n\r\n")
    assert reply.endswith(b"echo:hello")
    assert len(log) == 1
    entry = log[0]
    assert (entry.host, entry.decision, entry.reason) == ("localhost", "allow", "listed")
    assert entry.bytes_up == len(b"hello")
    assert entry.bytes_down == len(b"echo:hello")
    assert entry.ms >= 0


def test_connect_denied_host_403_and_logged() -> None:
    reply, log = asyncio.run(
        _with_proxy(
            frozenset({"example.com"}),
            frozenset({443}),
            "enforce",
            _connect("github.com", port=443),
        )
    )
    assert reply.startswith(b"HTTP/1.1 403")
    assert [(e.host, e.port, e.decision, e.reason) for e in log] == [
        ("github.com", 443, "deny", "not-listed")
    ]


def test_plain_http_get_405() -> None:
    async def get(proxy_port: int, up_port: int) -> bytes:
        reader, writer = await asyncio.open_connection("127.0.0.1", proxy_port)
        writer.write(b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n")
        await writer.drain()
        head = await reader.readuntil(b"\r\n\r\n")
        writer.close()
        return head

    reply, log = asyncio.run(_with_proxy(frozenset({"example.com"}), None, "enforce", get))
    assert reply.startswith(b"HTTP/1.1 405")
    assert log[0].decision == "deny"
    assert log[0].reason == "method-not-allowed"


def test_suffix_rule_matches_on_dot_boundary() -> None:
    allow = frozenset({"*.example.com"})
    ports = frozenset({443})
    assert decide("api.example.com", 443, allow, ports, "enforce") == ("allow", "listed")
    assert decide("a.b.example.com", 443, allow, ports, "enforce") == ("allow", "listed")
    assert decide("evilexample.com", 443, allow, ports, "enforce") == ("deny", "not-listed")
    assert decide("example.com", 443, allow, ports, "enforce") == ("deny", "not-listed")
    assert decide("API.Example.COM", 443, allow, ports, "enforce") == ("allow", "listed")


def test_exact_rule_is_exact() -> None:
    allow = frozenset({"api.example.com"})
    ports = frozenset({443})
    assert decide("api.example.com", 443, allow, ports, "enforce")[0] == "allow"
    assert decide("x.api.example.com", 443, allow, ports, "enforce")[0] == "deny"
    assert decide("api.example.com.evil.net", 443, allow, ports, "enforce")[0] == "deny"


def test_ip_literal_denied() -> None:
    ports = frozenset({443})
    assert decide("140.82.112.3", 443, frozenset({"github.com"}), ports, "enforce") == (
        "deny",
        "ip-literal",
    )
    assert decide("::1", 443, frozenset({"localhost"}), ports, "enforce") == ("deny", "ip-literal")
    assert decide("10.0.0.1", 443, frozenset({"10.0.0.1"}), ports, "enforce") == ("allow", "listed")
    reply, log = asyncio.run(
        _with_proxy(frozenset({"localhost"}), None, "enforce", _connect("127.0.0.1"))
    )
    assert reply.startswith(b"HTTP/1.1 403")
    assert log[0].reason == "ip-literal"


def test_port_not_in_ports_denied() -> None:
    reply, log = asyncio.run(
        _with_proxy(frozenset({"localhost"}), frozenset({443}), "enforce", _connect("localhost"))
    )
    assert reply.startswith(b"HTTP/1.1 403")
    assert log[0].decision == "deny"
    assert log[0].reason == "port-not-allowed"


def test_log_only_allows_and_marks_unlisted() -> None:
    reply, log = asyncio.run(_with_proxy(frozenset(), None, "log-only", _connect("localhost")))
    assert reply.endswith(b"echo:hello")
    assert (log[0].decision, log[0].reason) == ("allow", "log-only:not-listed")
    listed, _ = asyncio.run(
        _with_proxy(frozenset({"localhost"}), None, "log-only", _connect("localhost"))
    )
    assert listed.endswith(b"echo:hello")


def test_read_proxy_log_skips_non_json_lines() -> None:
    line = json.dumps(
        {
            "ts": "2026-12-21T00:00:00+00:00",
            "host": "github.com",
            "port": 443,
            "decision": "deny",
            "reason": "not-listed",
            "bytes_up": 0,
            "bytes_down": 0,
            "ms": 1,
        }
    )
    entries = read_proxy_log(f"egress listening on 0.0.0.0:3128\n{line}\n\n")
    assert entries == [
        ProxyEntry("2026-12-21T00:00:00+00:00", "github.com", 443, "deny", "not-listed", 0, 0, 1)
    ]


def test_bad_mode_rejected() -> None:
    with pytest.raises(ValueError):
        decide("a.com", 443, frozenset(), frozenset({443}), "open")  # type: ignore[arg-type]
